#include "pyodbc.h"
#include "wrapper.h"
#include "textenc.h"
#include "connection.h"
#include "pyodbcmodule.h"
#include "errors.h"
#include "dbspecific.h"
#include "bcpsession.h"
#include <climits>
#include <cmath>
#include <cfloat>
#include <memory>
#include <new>
#ifndef _WIN32
#include <dlfcn.h>
#endif

static bool GetDriverName(HDBC hdbc, char* buf, SQLSMALLINT buflen)
{
    SQLSMALLINT outlen = 0;
    if (SQLGetInfo(hdbc, SQL_DRIVER_NAME, (SQLPOINTER)buf, buflen, &outlen) != SQL_SUCCESS)
        return false;
    buf[buflen - 1] = '\0';
    return true;
}

#ifdef __linux__
static bool FindMappedLibrary(const char* soname, char* out, size_t outcap)
{
    // Finds the absolute path of the mapped library whose file name is exactly `soname`.
    //
    // SQLGetInfo(SQL_DRIVER_NAME) reports a bare versioned soname such as
    // "libmsodbcsql-18.5.so.1.1", which dlopen cannot resolve unless its directory is on the loader
    // path, but the driver manager has already mapped the library, so /proc/self/maps has its path.
    // Only an exact match is accepted, so a process with two driver versions loaded gets the right one.

    FILE* f = fopen("/proc/self/maps", "r");
    if (!f)
        return false;
    char line[8192];
    bool found = false;
    while (!found && fgets(line, sizeof(line), f))
    {
        char* path = strchr(line, '/');
        if (!path)
            continue;
        size_t len = strlen(path);
        while (len && (path[len - 1] == '\n' || path[len - 1] == '\r'))
            path[--len] = '\0';
        const char* base = strrchr(path, '/') + 1;
        if (strcmp(base, soname) == 0 && len < outcap)
        {
            memcpy(out, path, len + 1);
            found = true;
        }
    }
    fclose(f);
    return found;
}
#endif

static void* FindDriverModule(const char* drv)
{
    // Returns a handle to the already-loaded driver library, never loading another copy.

#ifdef _WIN32
    return (void*)GetModuleHandleA(drv);
#else
    void* mod = dlopen(drv, RTLD_NOW | RTLD_NOLOAD);
#ifdef __linux__
    if (!mod)
    {
        const char* slash = strrchr(drv, '/');
        char path[4096];
        if (FindMappedLibrary(slash ? slash + 1 : drv, path, sizeof(path)))
        {
            TRACE("bcp: driver mapped at '%s'\n", path);
            mod = dlopen(path, RTLD_NOW | RTLD_NOLOAD);
        }
    }
#endif
    return mod;
#endif
}

template <class TFn>
static bool ResolveProc(void* mod, const char* name, TFn& out)
{
#ifdef _WIN32
    out = reinterpret_cast<TFn>(GetProcAddress((HMODULE)mod, name));
#else
    out = reinterpret_cast<TFn>(dlsym(mod, name));
#endif
    if (!out)
        TRACE("bcp: missing %s\n", name);
    return out != 0;
}

static bool IsMicrosoftDriver(const char* drv)
{
    // Returns true for the Microsoft ODBC Driver for SQL Server (msodbcsql*.dll, libmsodbcsql*).

    const char* base = strrchr(drv, '/');
    base = base ? base + 1 : drv;
    const char* prefix = strncmp(base, "lib", 3) == 0 ? base + 3 : base;
    char lower[16] = {0};
    for (int i = 0; i < 9 && prefix[i]; ++i)
        lower[i] = (prefix[i] >= 'A' && prefix[i] <= 'Z') ? (char)(prefix[i] + 32) : prefix[i];
    return strncmp(lower, "msodbcsql", 9) == 0;
}

static int GetDriverVersion(HDBC hdbc)
{
    // Returns the major version in SQLGetInfo(SQL_DRIVER_VER), "##.##.####", times 100 plus the
    // minor version (at most 99), or 0 if unknown.

    char ver[32] = {0};
    SQLSMALLINT outlen = 0;
    if (SQLGetInfo(hdbc, SQL_DRIVER_VER, (SQLPOINTER)ver, sizeof(ver), &outlen) != SQL_SUCCESS)
        return 0;
    ver[sizeof(ver) - 1] = '\0';
    const long major = strtol(ver, 0, 10);
    const char* point = strchr(ver, '.');
    const long minor = point ? strtol(point + 1, 0, 10) : 0;
    if (major <= 0 || major >= 10000 || minor < 0)
        return 0;
    return (int)(major * 100 + (minor > 99 ? 99 : minor));
}

static bool LoadDriverProcs(HDBC hdbc, int driverVersion, BcpProcs& out)
{
    // Resolves the BCP entry points from the driver behind hdbc.  Only the Microsoft ODBC Driver
    // 13 or later is used.  FreeTDS exports the same functions but differs in its conversions and
    // diagnostics, which the fast path's guarantees rest on.  SQL Server Native Client and Driver
    // 11 leave a failed bcp_batch or bcp_done without diagnostics when the Windows driver manager
    // pools connections, as pyodbc has it do by default, so their errors could not be raised.

    char drv[256] = {0};
    if (!GetDriverName(hdbc, drv, sizeof(drv)))
    {
        TRACE("bcp: SQLGetInfo(SQL_DRIVER_NAME) failed\n");
        return false;
    }
    TRACE("bcp: driver name = '%s'\n", drv);
    if (!IsMicrosoftDriver(drv))
    {
        TRACE("bcp: not the Microsoft ODBC Driver for SQL Server\n");
        return false;
    }
    if (driverVersion < 1300)
    {
        TRACE("bcp: driver version %d is older than 13\n", driverVersion / 100);
        return false;
    }

    void* mod = FindDriverModule(drv);
    if (!mod)
    {
        TRACE("bcp: driver module '%s' is not loaded\n", drv);
        return false;
    }
    return ResolveProc(mod, "bcp_initW",   out.bcp_initW)
        && ResolveProc(mod, "bcp_bind",    out.bcp_bind)
        && ResolveProc(mod, "bcp_collen",  out.bcp_collen)
        && ResolveProc(mod, "bcp_sendrow", out.bcp_sendrow)
        && ResolveProc(mod, "bcp_batch",   out.bcp_batch)
        && ResolveProc(mod, "bcp_done",    out.bcp_done)
        && ResolveProc(mod, "bcp_control", out.bcp_control);
}

bool BcpEnsureLoaded(Connection* cnxn)
{
    if (cnxn->bcp)
        return cnxn->bcp->loaded;
    if (!cnxn->hdbc)
        return false;
    BcpState* state = (BcpState*)PyMem_Calloc(1, sizeof(BcpState));
    if (!state)
    {
        PyErr_NoMemory();
        return false;
    }
    state->driverVersion = GetDriverVersion(cnxn->hdbc);
    state->loaded = LoadDriverProcs(cnxn->hdbc, state->driverVersion, state->procs);
    cnxn->bcp = state;
    return state->loaded;
}

bool BcpIsEnabled(HDBC hdbc)
{
    SQLUINTEGER value = 0;
    SQLRETURN rc = SQLGetConnectAttr(hdbc, SQL_COPT_SS_BCP, &value, SQL_IS_UINTEGER, 0);
    return SQL_SUCCEEDED(rc) && value == SQL_BCP_ON;
}

bool BcpSetAutocommit(HDBC hdbc, bool on)
{
    SQLRETURN rc;
    Py_BEGIN_ALLOW_THREADS
    rc = SQLSetConnectAttr(hdbc, SQL_ATTR_AUTOCOMMIT,
                           (SQLPOINTER)(uintptr_t)(on ? SQL_AUTOCOMMIT_ON : SQL_AUTOCOMMIT_OFF), SQL_IS_UINTEGER);
    Py_END_ALLOW_THREADS
    return SQL_SUCCEEDED(rc);
}

bool BcpEndTransaction(HDBC hdbc, bool commit)
{
    SQLRETURN rc;
    Py_BEGIN_ALLOW_THREADS
    rc = SQLEndTran(SQL_HANDLE_DBC, hdbc, commit ? SQL_COMMIT : SQL_ROLLBACK);
    Py_END_ALLOW_THREADS
    return SQL_SUCCEEDED(rc);
}

void WriteLittleEndian(unsigned char* dst, unsigned long long v, int len)
{
    for (int i = 0; i < len; ++i)
        dst[i] = (unsigned char)((v >> (8 * i)) & 0xFF);
}

static DBINT FixedSizeOf(int hostType)
{
    switch (hostType)
    {
    case SQLBIT:      return 1;
    case SQLINT2:     return 2;
    case SQLINT4:     return 4;
    case SQLFLT4:     return 4;
    case SQLINT8:     return 8;
    case SQLFLT8:     return 8;
    case SQLUNIQUEID: return 16;
    }
    return 0;
}

bool BcpAllocColumn(BcpCol* c)
{
    c->fixedSize = c->prefix ? 0 : FixedSizeOf(c->hostType);
    c->scratchCap = c->prefix ? (size_t)c->prefix + 256 : (size_t)c->fixedSize;
    c->scratch = (unsigned char*)PyMem_Calloc(1, c->scratchCap);
    if (!c->scratch)
    {
        PyErr_NoMemory();
        return false;
    }
    if (c->prefix)
        WriteLittleEndian(c->scratch, ~0ULL, c->prefix);
    return true;
}

void BcpFreeColumns(BcpCol* cols, int ncols)
{
    if (!cols)
        return;
    for (int i = 0; i < ncols; ++i)
        PyMem_Free(cols[i].scratch);
    PyMem_Free(cols);
}

bool BcpBindColumn(Connection* cnxn, BcpCol* c)
{
    const DBINT cbData = c->prefix ? SQL_VARLEN_DATA : c->fixedSize;
    return cnxn->bcp->procs.bcp_bind(cnxn->hdbc, c->scratch, c->prefix, cbData, 0, 0,
                                     c->hostType, c->ordinal) == SUCCEED;
}

bool BcpPutNull(Connection* cnxn, BcpCol* c)
{
    if (c->prefix)
    {
        WriteLittleEndian(c->scratch, ~0ULL, c->prefix);
        return true;
    }
    if (cnxn->bcp->procs.bcp_collen(cnxn->hdbc, SQL_NULL_DATA, c->ordinal) == FAIL)
        return false;
    c->wasNull = true;
    return true;
}

bool BcpPutFixed(Connection* cnxn, BcpCol* c, const void* value)
{
    memcpy(c->scratch, value, (size_t)c->fixedSize);
    if (c->wasNull)
    {
        if (cnxn->bcp->procs.bcp_collen(cnxn->hdbc, c->fixedSize, c->ordinal) == FAIL)
            return false;
        c->wasNull = false;
    }
    return true;
}

static bool ReserveVarlen(Connection* cnxn, BcpCol* c, long long n)
{
    // Makes room for n data bytes after the prefix, rebinding the column to a bigger buffer, and
    // writes the prefix (and, for setsCollen columns, bcp_collen).  The buffer grows geometrically
    // so a column of steadily longer values does not rebind on every row.  The old buffer is freed
    // only once the driver has taken the new one, so a failed rebind leaves it reading valid memory.

    if (n > (long long)INT_MAX - c->prefix)
    {
        PyErr_SetString(PyExc_OverflowError, "value too long for a BCP column");
        return false;
    }
    const size_t need = (size_t)c->prefix + (size_t)n;
    if (need > c->scratchCap)
    {
        const size_t cap = c->scratchCap * 2 > need ? c->scratchCap * 2 : need;
        unsigned char* p = (unsigned char*)PyMem_Malloc(cap);
        if (!p)
        {
            PyErr_NoMemory();
            return false;
        }
        unsigned char* old = c->scratch;
        const size_t oldCap = c->scratchCap;
        c->scratch = p;
        c->scratchCap = cap;
        if (!BcpBindColumn(cnxn, c))
        {
            c->scratch = old;
            c->scratchCap = oldCap;
            PyMem_Free(p);
            return false;
        }
        PyMem_Free(old);
    }
    WriteLittleEndian(c->scratch, (unsigned long long)n, c->prefix);
    return !c->setsCollen || cnxn->bcp->procs.bcp_collen(cnxn->hdbc, (DBINT)n, c->ordinal) != FAIL;
}

bool BcpPutBytes(Connection* cnxn, BcpCol* c, const void* data, Py_ssize_t n)
{
    if (!ReserveVarlen(cnxn, c, n))
        return false;
    if (n > 0)
        memcpy(c->scratch + c->prefix, data, (size_t)n);
    return true;
}

bool BcpPutWidened(Connection* cnxn, BcpCol* c, const unsigned char* text, Py_ssize_t n)
{
    if (!ReserveVarlen(cnxn, c, 2LL * n))
        return false;
    unsigned char* dst = c->scratch + c->prefix;
    for (Py_ssize_t i = 0; i < n; ++i)
    {
        dst[2 * i]     = text[i];
        dst[2 * i + 1] = 0;
    }
    return true;
}

bool BcpPutWideStr(Connection* cnxn, BcpCol* c, PyObject* s)
{
    if (PyUnicode_KIND(s) == PyUnicode_1BYTE_KIND)
        return BcpPutWidened(cnxn, c, PyUnicode_1BYTE_DATA(s), PyUnicode_GET_LENGTH(s));
    Object utf16(PyUnicode_AsEncodedString(s, "utf-16-le", "strict"));
    if (!utf16.IsValid())
        return false;
    return BcpPutBytes(cnxn, c, PyBytes_AS_STRING(utf16.Get()), PyBytes_GET_SIZE(utf16.Get()));
}

struct LowLevelValue
{
    // A low-level API value converted for its column, ready to be written without running any
    // Python code.  `holder` keeps variable-length data alive: the immutable str or bytes it
    // points into, a copy of a bytearray, or the UTF-16 encoding of a str.  `widen` marks 8-bit
    // text (an ASCII or Latin-1 str) still to be widened for a SQLNCHAR column.

    bool isNull;
    unsigned char fixed[16];
    PyObject* holder;
    const unsigned char* data;
    Py_ssize_t size;
    bool widen;

    LowLevelValue() : isNull(true), holder(0), data(0), size(0), widen(false) {}
    LowLevelValue(const LowLevelValue&) = delete;
    LowLevelValue& operator=(const LowLevelValue&) = delete;
    ~LowLevelValue() { Py_XDECREF(holder); }
};

static bool ConvertLowLevelInteger(const BcpCol* c, PyObject* value, LowLevelValue* out)
{
    if (!PyLong_Check(value))
    {
        PyErr_Format(PyExc_TypeError, "an int is required for an integer BCP column, not %.100s", Py_TYPE(value)->tp_name);
        return false;
    }
    long long v = PyLong_AsLongLong(value);
    if (v == -1 && PyErr_Occurred())
        return false;
    if (c->hostType == SQLINT2)
    {
        if (v < SHRT_MIN || v > SHRT_MAX)
        {
            PyErr_SetString(PyExc_OverflowError, "value out of range for a SQLINT2 BCP column");
            return false;
        }
        short s = (short)v;
        memcpy(out->fixed, &s, sizeof(s));
    }
    else if (c->hostType == SQLINT4)
    {
        if (v < INT_MIN || v > INT_MAX)
        {
            PyErr_SetString(PyExc_OverflowError, "value out of range for a SQLINT4 BCP column");
            return false;
        }
        int i = (int)v;
        memcpy(out->fixed, &i, sizeof(i));
    }
    else
    {
        memcpy(out->fixed, &v, sizeof(v));
    }
    return true;
}

static bool ConvertLowLevelFloat(const BcpCol* c, PyObject* value, LowLevelValue* out)
{
    double d = PyFloat_AsDouble(value);
    if (d == -1.0 && PyErr_Occurred())
        return false;
    if (c->hostType == SQLFLT8)
    {
        memcpy(out->fixed, &d, sizeof(d));
        return true;
    }
    if (std::isfinite(d) && std::fabs(d) > FLT_MAX)
    {
        PyErr_SetString(PyExc_OverflowError, "value out of range for a SQLFLT4 BCP column");
        return false;
    }
    float f = (float)d;
    memcpy(out->fixed, &f, sizeof(f));
    return true;
}

static bool ConvertLowLevelBit(PyObject* value, LowLevelValue* out)
{
    if (!PyLong_Check(value))
    {
        PyErr_Format(PyExc_TypeError, "a bool is required for a SQLBIT BCP column, not %.100s", Py_TYPE(value)->tp_name);
        return false;
    }
    long long v = PyLong_AsLongLong(value);
    if (v == -1 && PyErr_Occurred())
        return false;
    if (v != 0 && v != 1)
    {
        PyErr_SetString(PyExc_ValueError, "SQLBIT BCP columns take True, False, 0 or 1");
        return false;
    }
    out->fixed[0] = (unsigned char)v;
    return true;
}

static bool ConvertLowLevelUuid(PyObject* value, LowLevelValue* out)
{
    if (PyBytes_Check(value) && PyBytes_GET_SIZE(value) == 16)
    {
        memcpy(out->fixed, PyBytes_AS_STRING(value), 16);
        return true;
    }
    PyObject* uuid_cls = 0;
    if (IsInstanceForThread(value, "uuid", "UUID", &uuid_cls) && uuid_cls)
    {
        Py_DECREF(uuid_cls);
        Object le(PyObject_GetAttrString(value, "bytes_le"));
        if (!le.IsValid())
            return false;
        if (PyBytes_Check(le.Get()) && PyBytes_GET_SIZE(le.Get()) == 16)
        {
            memcpy(out->fixed, PyBytes_AS_STRING(le.Get()), 16);
            return true;
        }
    }
    if (!PyErr_Occurred())
        PyErr_SetString(PyExc_TypeError, "a uuid.UUID or 16 bytes is required for a SQLUNIQUEID BCP column");
    return false;
}

static void HoldReference(LowLevelValue* out, PyObject* owner, const void* data, Py_ssize_t size)
{
    // Holds a reference to immutable data (bytes or an ASCII/Latin-1 str) without copying it.

    Py_INCREF(owner);
    out->holder = owner;
    out->data = (const unsigned char*)data;
    out->size = size;
}

static bool ConvertLowLevelBinary(PyObject* value, LowLevelValue* out)
{
    // Bytes as they are; a bytearray is copied, since later Python code could resize it.

    if (PyBytes_Check(value))
    {
        HoldReference(out, value, PyBytes_AS_STRING(value), PyBytes_GET_SIZE(value));
        return true;
    }
    PyObject* copy = PyBytes_FromStringAndSize(PyByteArray_AS_STRING(value), PyByteArray_GET_SIZE(value));
    if (!copy)
        return false;
    out->holder = copy;
    out->data = (const unsigned char*)PyBytes_AS_STRING(copy);
    out->size = PyBytes_GET_SIZE(copy);
    return true;
}

static bool ConvertLowLevelCharacter(PyObject* value, LowLevelValue* out)
{
    // SQLCHARACTER data is read in the client's ANSI code page, so only bytes (already encoded by
    // the caller) and ASCII str, which every code page shares, can be sent unchanged.

    if (PyUnicode_Check(value))
    {
        if (!PyUnicode_IS_ASCII(value))
        {
            PyErr_SetString(PyExc_ValueError,
                            "SQLCHARACTER BCP columns are read in the client code page, so they only take "
                            "ASCII str or encoded bytes; use SQLNCHAR for other text");
            return false;
        }
        HoldReference(out, value, PyUnicode_1BYTE_DATA(value), PyUnicode_GET_LENGTH(value));
        return true;
    }
    if (PyBytes_Check(value) || PyByteArray_Check(value))
        return ConvertLowLevelBinary(value, out);
    PyErr_Format(PyExc_TypeError, "a str or bytes is required for a SQLCHARACTER BCP column, not %.100s", Py_TYPE(value)->tp_name);
    return false;
}

static bool ConvertLowLevelWide(PyObject* value, LowLevelValue* out)
{
    // A str as UTF-16LE: a 1-byte str is widened when written, a wider one encoded now.

    if (!PyUnicode_Check(value))
    {
        PyErr_Format(PyExc_TypeError, "a str is required for a SQLNCHAR BCP column, not %.100s", Py_TYPE(value)->tp_name);
        return false;
    }
    if (PyUnicode_KIND(value) == PyUnicode_1BYTE_KIND)
    {
        HoldReference(out, value, PyUnicode_1BYTE_DATA(value), PyUnicode_GET_LENGTH(value));
        out->widen = true;
        return true;
    }
    PyObject* utf16 = PyUnicode_AsEncodedString(value, "utf-16-le", "strict");
    if (!utf16)
        return false;
    out->holder = utf16;
    out->data = (const unsigned char*)PyBytes_AS_STRING(utf16);
    out->size = PyBytes_GET_SIZE(utf16);
    return true;
}

static bool ConvertLowLevelValue(const BcpCol* c, PyObject* value, LowLevelValue* out)
{
    // Converts a Python value for a low-level API column of the given host type.  This is where
    // user code can run (__float__, uuid attributes), so it touches neither the column buffer nor
    // the driver: WriteLowLevelValue does that once the caller has checked the session survived.

    out->isNull = value == Py_None;
    if (out->isNull)
        return true;

    switch (c->hostType)
    {
    case SQLBIT:
        return ConvertLowLevelBit(value, out);
    case SQLINT2:
    case SQLINT4:
    case SQLINT8:
        return ConvertLowLevelInteger(c, value, out);
    case SQLFLT4:
    case SQLFLT8:
        return ConvertLowLevelFloat(c, value, out);
    case SQLUNIQUEID:
        return ConvertLowLevelUuid(value, out);
    case SQLCHARACTER:
        return ConvertLowLevelCharacter(value, out);
    case SQLNCHAR:
        return ConvertLowLevelWide(value, out);
    case SQLBINARY:
        if (PyBytes_Check(value) || PyByteArray_Check(value))
            return ConvertLowLevelBinary(value, out);
        PyErr_Format(PyExc_TypeError, "bytes are required for a SQLBINARY BCP column, not %.100s", Py_TYPE(value)->tp_name);
        return false;
    }
    PyErr_SetString(PyExc_TypeError, "unsupported BCP host type");
    return false;
}

static bool WriteLowLevelValue(Connection* cnxn, BcpCol* c, const LowLevelValue& value)
{
    // Writes a converted value into its column for the next row.  Returns false with a Python
    // exception set, or with the driver diagnostics on the hdbc.

    if (value.isNull)
        return BcpPutNull(cnxn, c);
    if (!c->prefix)
        return BcpPutFixed(cnxn, c, value.fixed);
    if (value.widen)
        return BcpPutWidened(cnxn, c, value.data, value.size);
    return BcpPutBytes(cnxn, c, value.data, value.size);
}

struct BcpCtx
{
    // The columns bound by BcpBindColumns, held in a capsule.

    Connection* conn;
    int ncols;
    BcpCol* cols;
};

static const char* BCPCTX_CAPSULE = "pyodbc.BCPContext";

static void FreeContext(PyObject* cap)
{
    BcpCtx* ctx = (BcpCtx*)PyCapsule_GetPointer(cap, BCPCTX_CAPSULE);
    if (!ctx)
        return;
    BcpFreeColumns(ctx->cols, ctx->ncols);
    PyMem_Free(ctx);
}

static void ReleaseSession(BcpState* state)
{
    // Drops the connection's reference to the bound context and frees the session's table name
    // and hints.

    PyMem_Free(state->tableName);
    PyMem_Free(state->hints);
    state->tableName = state->hints = 0;
    if (!state->context)
        return;
    BcpCtx* ctx = (BcpCtx*)PyCapsule_GetPointer(state->context, BCPCTX_CAPSULE);
    if (ctx)
        ctx->conn = 0;
    Py_CLEAR(state->context);
}

void BcpFreeState(BcpState* state)
{
    ReleaseSession(state);
    PyMem_Free(state);
}

SQLWCHAR* BcpWideCopy(PyObject* s)
{
    if (PyUnicode_FindChar(s, 0, 0, PyUnicode_GET_LENGTH(s), 1) != -1)
    {
        PyErr_SetString(PyExc_ValueError, "BCP table names and hints must not contain a NUL character.");
        return 0;
    }
    SQLWChar wide(s, ENCSTR_UTF16NE);
    if (!wide.isValid())
        return 0;
    const SQLWCHAR* chars = wide;
    size_t n = 0;
    while (chars[n])
        ++n;
    SQLWCHAR* copy = (SQLWCHAR*)PyMem_Malloc((n + 1) * sizeof(SQLWCHAR));
    if (!copy)
    {
        PyErr_NoMemory();
        return 0;
    }
    memcpy(copy, chars, (n + 1) * sizeof(SQLWCHAR));
    return copy;
}

SQLWCHAR* BcpWideFromUtf8(const char* s)
{
    Object text(PyUnicode_DecodeUTF8(s, (Py_ssize_t)strlen(s), "strict"));
    return text.IsValid() ? BcpWideCopy(text) : 0;
}

static bool CheckAvailable(Connection* cnxn)
{
    // Returns true if the connection is open and uses a driver BCP works with, raising if not.

    if (cnxn->hdbc == SQL_NULL_HANDLE)
    {
        PyErr_SetString(ProgrammingError, "Attempt to use a closed connection.");
        return false;
    }
    if (!BcpEnsureLoaded(cnxn))
    {
        if (!PyErr_Occurred())
            PyErr_SetString(PyExc_NotImplementedError, "BCP needs the Microsoft ODBC Driver 13 or later for SQL Server.");
        return false;
    }
    if (cnxn->bcp->fastLoad)
    {
        PyErr_SetString(ProgrammingError, "A fast_executemany BCP load is running on this connection.");
        return false;
    }
    return true;
}

static bool CheckSession(Connection* cnxn)
{
    // Returns true if the connection also has a BCP session open, raising if not.

    if (!CheckAvailable(cnxn))
        return false;
    if (!cnxn->bcp->sessionOpen)
    {
        PyErr_SetString(ProgrammingError, "No BCP session is open; call bcp_init first.");
        return false;
    }
    return true;
}

static BcpCtx* GetBoundContext(Connection* cnxn, PyObject* cap)
{
    // Returns the context in `cap` if it is the one bound on the open session, raising if not.

    if (!cap || cap != cnxn->bcp->context)
    {
        PyErr_SetString(PyExc_ValueError, "Not the BCP context bound on this connection's open session.");
        return 0;
    }
    return (BcpCtx*)PyCapsule_GetPointer(cap, BCPCTX_CAPSULE);
}

static bool EndSessionTransaction(Connection* cnxn, bool commit)
{
    // Ends the session's own transaction, if it has one, and restores autocommit.  A failed
    // commit is raised (unless an exception is already set) and rolled back.

    BcpState* state = cnxn->bcp;
    if (!state->ownsTransaction)
        return true;
    bool ok = BcpEndTransaction(cnxn->hdbc, commit);
    if (!ok && commit)
    {
        if (!PyErr_Occurred())
            RaiseErrorFromHandle(cnxn, "SQLEndTran", cnxn->hdbc, SQL_NULL_HANDLE);
        BcpEndTransaction(cnxn->hdbc, false);
    }
    BcpSetAutocommit(cnxn->hdbc, true);
    state->ownsTransaction = false;
    return ok || !commit;
}

static void AbandonSession(Connection* cnxn)
{
    // Closes the session without keeping the rows sent since the last batch, after an error that
    // has already been raised.

    BcpState* state = cnxn->bcp;
    Py_BEGIN_ALLOW_THREADS
    state->procs.bcp_done(cnxn->hdbc);
    Py_END_ALLOW_THREADS
    EndSessionTransaction(cnxn, false);
    state->sessionOpen = false;
    ReleaseSession(state);
}

static bool EndBatch(Connection* cnxn, DBINT* rows)
{
    // Ends the current batch with bcp_batch, committing it in autocommit mode; raises on failure.
    // The batch is over either way, so the count of rows towards the next one restarts first.

    BcpState* state = cnxn->bcp;
    state->unbatchedRows = 0;
    DBINT n;
    Py_BEGIN_ALLOW_THREADS
    n = state->procs.bcp_batch(cnxn->hdbc);
    Py_END_ALLOW_THREADS
    if (n < 0)
    {
        RaiseErrorFromHandle(cnxn, "bcp_batch", cnxn->hdbc, SQL_NULL_HANDLE);
        return false;
    }
    if (state->ownsTransaction && !BcpEndTransaction(cnxn->hdbc, true))
    {
        RaiseErrorFromHandle(cnxn, "SQLEndTran", cnxn->hdbc, SQL_NULL_HANDLE);
        return false;
    }
    if (rows)
        *rows = n;
    return true;
}

bool BcpInit(Connection* cnxn, PyObject* table, long batchRows, bool keepNulls, PyObject* hints, long maxErrors)
{
    if (!CheckAvailable(cnxn))
        return false;
    BcpState* state = cnxn->bcp;
    if (state->sessionOpen)
    {
        PyErr_SetString(ProgrammingError, "A BCP session is already open; call bcp_done first.");
        return false;
    }

    state->tableName = BcpWideCopy(table);
    if (!state->tableName)
        return false;
    if (hints != Py_None && PyUnicode_GET_LENGTH(hints) > 0 && !(state->hints = BcpWideCopy(hints)))
    {
        ReleaseSession(state);
        return false;
    }
    state->ownsTransaction = cnxn->nAutoCommit == SQL_AUTOCOMMIT_ON;
    if (state->ownsTransaction && !BcpSetAutocommit(cnxn->hdbc, false))
    {
        state->ownsTransaction = false;
        ReleaseSession(state);
        RaiseErrorFromHandle(cnxn, "SQLSetConnectAttr", cnxn->hdbc, SQL_NULL_HANDLE);
        return false;
    }
    SQLRETURN rc;
    Py_BEGIN_ALLOW_THREADS
    rc = state->procs.bcp_initW(cnxn->hdbc, state->tableName, 0, 0, DB_IN);
    Py_END_ALLOW_THREADS
    if (rc != SUCCEED)
    {
        RaiseErrorFromHandle(cnxn, "bcp_init", cnxn->hdbc, SQL_NULL_HANDLE);
        EndSessionTransaction(cnxn, false);
        ReleaseSession(state);
        return false;
    }
    state->sessionOpen = true;
    state->rowReady = false;
    state->batchRows = batchRows;
    state->unbatchedRows = 0;

    const char* failed = 0;
    if (keepNulls && state->procs.bcp_control(cnxn->hdbc, BCPKEEPNULLS, (void*)(uintptr_t)1) != SUCCEED)
        failed = "bcp_control(BCPKEEPNULLS)";
    else if (maxErrors > 0 && state->procs.bcp_control(cnxn->hdbc, BCPMAXERRS, (void*)(uintptr_t)maxErrors) != SUCCEED)
        failed = "bcp_control(BCPMAXERRS)";
    else if (state->hints && state->procs.bcp_control(cnxn->hdbc, BCPHINTSW, (void*)state->hints) != SUCCEED)
        failed = "bcp_control(BCPHINTS)";
    if (failed)
    {
        RaiseErrorFromHandle(cnxn, failed, cnxn->hdbc, SQL_NULL_HANDLE);
        AbandonSession(cnxn);
        return false;
    }
    return true;
}

static bool IsLowLevelHostType(long t, bool* fixed)
{
    *fixed = t == SQLBIT || t == SQLINT2 || t == SQLINT4 || t == SQLINT8 || t == SQLFLT4 || t == SQLFLT8 || t == SQLUNIQUEID;
    return *fixed || t == SQLBINARY || t == SQLCHARACTER || t == SQLNCHAR;
}

PyObject* BcpBindColumns(Connection* cnxn, PyObject* types)
{
    if (!CheckSession(cnxn))
        return 0;
    BcpState* state = cnxn->bcp;
    if (state->context)
    {
        PyErr_SetString(ProgrammingError, "The columns of this BCP session are already bound.");
        return 0;
    }

    Object seq(PySequence_Tuple(types));
    if (!seq.IsValid())
    {
        if (PyErr_ExceptionMatches(PyExc_TypeError))
        {
            PyErr_Clear();
            PyErr_SetString(PyExc_TypeError, "types must be a sequence of BCP host types");
        }
        return 0;
    }
    const Py_ssize_t ncols = PyTuple_GET_SIZE(seq.Get());
    if (ncols <= 0 || ncols > INT_MAX)
    {
        PyErr_SetString(PyExc_ValueError, "types must not be empty");
        return 0;
    }

    BcpCtx* ctx = (BcpCtx*)PyMem_Calloc(1, sizeof(BcpCtx));
    if (!ctx)
        return PyErr_NoMemory();
    ctx->cols = (BcpCol*)PyMem_Calloc((size_t)ncols, sizeof(BcpCol));
    if (!ctx->cols)
    {
        PyMem_Free(ctx);
        return PyErr_NoMemory();
    }
    ctx->ncols = (int)ncols;
    Object cap(PyCapsule_New(ctx, BCPCTX_CAPSULE, FreeContext));
    if (!cap.IsValid())
    {
        BcpFreeColumns(ctx->cols, ctx->ncols);
        PyMem_Free(ctx);
        return 0;
    }

    for (int i = 0; i < ctx->ncols; ++i)
    {
        long t = PyLong_AsLong(PyTuple_GET_ITEM(seq.Get(), i));
        if (t == -1 && PyErr_Occurred())
            return 0;
        bool fixed;
        if (!IsLowLevelHostType(t, &fixed))
        {
            PyErr_Format(PyExc_ValueError, "Unsupported BCP host type %ld in types[%d].", t, i);
            return 0;
        }
        BcpCol* c = &ctx->cols[i];
        c->ordinal = i + 1;
        c->hostType = (int)t;
        c->prefix = fixed ? 0 : 8;
        c->setsCollen = !fixed;
    }

    // Reading the types can run Python code (__index__), so the session is checked again.
    if (!CheckSession(cnxn))
        return 0;
    if (cnxn->bcp != state || state->context)
    {
        PyErr_SetString(ProgrammingError, "The BCP session changed while its column types were read.");
        return 0;
    }
    for (int i = 0; i < ctx->ncols; ++i)
        if (!BcpAllocColumn(&ctx->cols[i]))
            return 0;

    for (int i = 0; i < ctx->ncols; ++i)
    {
        if (!BcpBindColumn(cnxn, &ctx->cols[i]))
        {
            RaiseErrorFromHandle(cnxn, "bcp_bind", cnxn->hdbc, SQL_NULL_HANDLE);
            state->context = cap.Detach();
            AbandonSession(cnxn);
            return 0;
        }
    }

    ctx->conn = cnxn;
    state->context = cap.Get();
    Py_INCREF(state->context);
    return cap.Detach();
}

bool BcpSetRow(Connection* cnxn, PyObject* cap, PyObject* row)
{
    if (!CheckSession(cnxn))
        return false;
    BcpCtx* ctx = GetBoundContext(cnxn, cap);
    if (!ctx)
        return false;
    cnxn->bcp->rowReady = false;

    std::unique_ptr<LowLevelValue[]> values(new (std::nothrow) LowLevelValue[(size_t)ctx->ncols]);
    if (!values)
    {
        PyErr_NoMemory();
        return false;
    }
    for (int i = 0; i < ctx->ncols; ++i)
    {
        if (!(PyTuple_Check(row) || PyList_Check(row)) || PySequence_Fast_GET_SIZE(row) != ctx->ncols)
        {
            PyErr_SetString(PyExc_TypeError, "row must be a tuple or list with one value per bound column");
            return false;
        }
        Object cell(PySequence_Fast_GET_ITEM(row, i));
        Py_INCREF(cell.Get());
        if (!ConvertLowLevelValue(&ctx->cols[i], cell, &values[(size_t)i]))
            return false;
    }

    if (!cnxn->hdbc || !cnxn->bcp || !cnxn->bcp->sessionOpen || cnxn->bcp->context != cap)
    {
        PyErr_SetString(ProgrammingError, "The BCP session changed while the row was being converted.");
        return false;
    }
    for (int i = 0; i < ctx->ncols; ++i)
    {
        if (!WriteLowLevelValue(cnxn, &ctx->cols[i], values[(size_t)i]))
        {
            if (!PyErr_Occurred())
                RaiseErrorFromHandle(cnxn, "bcp_collen", cnxn->hdbc, SQL_NULL_HANDLE);
            return false;
        }
    }
    cnxn->bcp->rowReady = true;
    return true;
}

bool BcpSendRow(Connection* cnxn)
{
    if (!CheckSession(cnxn))
        return false;
    BcpState* state = cnxn->bcp;
    if (!state->context)
    {
        PyErr_SetString(ProgrammingError, "Bind the columns with bcp_bind_columns first.");
        return false;
    }
    if (!state->rowReady)
    {
        PyErr_SetString(ProgrammingError, "Prepare the row with bcp_setrow first.");
        return false;
    }
    state->rowReady = false;

    SQLRETURN rc;
    Py_BEGIN_ALLOW_THREADS
    rc = state->procs.bcp_sendrow(cnxn->hdbc);
    Py_END_ALLOW_THREADS
    if (rc != SUCCEED)
    {
        RaiseErrorFromHandle(cnxn, "bcp_sendrow", cnxn->hdbc, SQL_NULL_HANDLE);
        return false;
    }

    return state->batchRows <= 0 || ++state->unbatchedRows < state->batchRows || EndBatch(cnxn, 0);
}

bool BcpBatch(Connection* cnxn, PyObject* cap, DBINT* rows)
{
    if (!CheckSession(cnxn))
        return false;
    if (cap && cap != Py_None && !GetBoundContext(cnxn, cap))
        return false;
    return EndBatch(cnxn, rows);
}

bool BcpDone(Connection* cnxn, DBINT* rows)
{
    if (!CheckSession(cnxn))
        return false;
    BcpState* state = cnxn->bcp;
    DBINT n;
    Py_BEGIN_ALLOW_THREADS
    n = state->procs.bcp_done(cnxn->hdbc);
    Py_END_ALLOW_THREADS
    bool ok = n >= 0;
    if (!ok)
        RaiseErrorFromHandle(cnxn, "bcp_done", cnxn->hdbc, SQL_NULL_HANDLE);
    if (!EndSessionTransaction(cnxn, ok))
        ok = false;
    state->sessionOpen = false;
    ReleaseSession(state);
    *rows = n;
    return ok;
}
