// The SQL Server bulk copy (BCP) fast path for Cursor.executemany.
//
// When cursor.fast_executemany and cursor.use_bcp_fast are set, an INSERT of a single
// parameterized VALUES row is carried out with the BCP API instead of an array of parameter
// sets.  The path is an optimisation only: it must store exactly what the plain fast path would,
// so anything it cannot reproduce faithfully is detected before bcp_init and left to that path.
// Once rows are streaming, a failure rolls back everything this call sent and raises.  Values
// the path converts itself, where the driver's conversion would differ from the server's, are
// shaped in bcpconvert.cpp.

#include "pyodbc.h"
#include "wrapper.h"
#include "textenc.h"
#include "pyodbcmodule.h"
#include "connection.h"
#include "cursor.h"
#include "errors.h"
#include "dbspecific.h"
#include "bcpsession.h"
#include "bcpinsert.h"
#include "bcpconvert.h"
#include "bcpexecutemany.h"
#include <datetime.h>
#include <cmath>

void BcpExecuteMany_init()
{
    PyDateTime_IMPORT;
    BcpConvert_init();
}

// The setinputsizes entry for a parameter, by the SQL type the plain path then sends each value
// as, for the server to convert to the column's type.  ENTRY_NONE is a missing or None entry,
// which leaves the parameter typed as its column.
enum Entry
{
    ENTRY_NONE,
    ENTRY_TEXT,
    ENTRY_BIT,
    ENTRY_BIGINT,
    ENTRY_DOUBLE,
    ENTRY_NUMERIC,
    ENTRY_TIMESTAMP,
    ENTRY_DATE,
};

struct ColumnPlan
{
    // One bound column: where it goes, what the rows hold for it, and its capacity in characters
    // (text) or bytes (binary), or -1 where no limit applies.  `entry` is its parameter's
    // setinputsizes entry, with that entry's size (the nvarchar length or numeric precision) and
    // digits (the numeric scale).  `exactChars` is the bitmap MapExactChars makes, or null, and
    // `asciiText` says the column takes only ASCII text (see TakesOnlyAscii).

    const BcpTargetColumn* target;
    int ordinal;
    int destination;
    long capacity;
    unsigned classes;
    PyTypeObject* lastType;
    unsigned lastClass;
    int entry;
    long entrySize;
    long entryDigits;
    uint32_t* exactChars;
    bool asciiText;
};

struct LoadTransaction
{
    // How the load runs inside a transaction: in autocommit mode autocommit is suspended so the
    // load is its own transaction; in manual-commit mode a savepoint marks where it started.

    bool autocommitSuspended;
    bool savepoint;
};

struct BcpLoad
{
    // Everything a load allocates, freed when it goes out of scope.
    //
    // `cols` holds the ncols columns the rows' values go to, then nfill filler columns: the table
    // columns after the last of those, which BCP requires bound and which are always NULL so the
    // server fills them in.  keepNulls says whether BCPKEEPNULLS is set.
    //
    // The load holds its own reference to the connection, as Python code run while a row is filled
    // (a UUID subclass's bytes_le, say) can close the cursor, which drops the cursor's reference to
    // it.  `sizes` is a snapshot of the cursor's setinputsizes entries, which the caller can change
    // while the GIL is released.  `tableName` is what bcp_init was given, kept until the bulk copy
    // ends.  While the copy runs the connection's BCP state marks a session open (`sessionMarked`),
    // so autocommit and the low-level API are refused and closing the connection abandons the copy.

    Object cnxnRef;
    Cursor* cursor;
    Connection* cnxn;
    BcpInsert insert;
    bool insertParsed;
    BcpTarget target;
    ColumnPlan* plans;
    BcpCol* cols;
    int ncols;
    int nfill;
    bool keepNulls;
    Object sizes;
    Object rows;
    Object decimalType;
    Object decimalFormat;
    Object adjustedName;
    SQLWCHAR* tableName;
    bool sessionMarked;

    explicit BcpLoad(Cursor* cur)
        : cnxnRef(Py_NewRef((PyObject*)cur->cnxn)), cursor(cur), cnxn(cur->cnxn), insertParsed(false),
          plans(0), cols(0), ncols(0), nfill(0), keepNulls(true), tableName(0), sessionMarked(false)
    {
        target.ncols = 0;
        target.cols = 0;
    }

    BcpLoad(const BcpLoad&) = delete;
    BcpLoad& operator=(const BcpLoad&) = delete;

    // Marks the connection's BCP session open for this load, which owns its transaction in autocommit mode.
    void MarkSession(bool ownsTransaction)
    {
        cnxn->bcp->sessionOpen = cnxn->bcp->fastLoad = true;
        cnxn->bcp->ownsTransaction = ownsTransaction;
        sessionMarked = true;
    }

    ~BcpLoad()
    {
        if (sessionMarked && cnxn->bcp)
            cnxn->bcp->sessionOpen = cnxn->bcp->fastLoad = cnxn->bcp->ownsTransaction = false;
        PyMem_Free(tableName);
        if (insertParsed)
            BcpFreeInsert(&insert);
        BcpFreeTarget(&target);
        for (int i = 0; plans && i < ncols; ++i)
            PyMem_Free(plans[i].exactChars);
        PyMem_Free(plans);
        BcpFreeColumns(cols, ncols + nfill);
    }
};

static int DestinationOf(const BcpTargetColumn& col)
{
    // The category of a destination column, or DEST_UNSUPPORTED for one the path leaves to the
    // plain path.

    switch (col.systemType)
    {
    case 35: case 99: case 167: case 175: case 231: case 239:
        return DEST_CHAR;
    case 241:
        return DEST_XML;
    case 34: case 165: case 173:
        return DEST_BINARY;
    case 48: case 52: case 56: case 127:
        return DEST_INTEGER;
    case 104:
        return DEST_BIT;
    case 59: case 62:
        return DEST_FLOAT;
    case 106: case 108:
        return DEST_DECIMAL;
    case 60: case 122:
        return DEST_MONEY;
    case 40:
        return DEST_DATE;
    case 41:
        return DEST_TIME;
    case 42:
        return DEST_DATETIME2;
    case 43:
        return DEST_DATETIMEOFFSET;
    case 61:
        return DEST_DATETIME;
    case 58:
        return DEST_SMALLDATETIME;
    case 36:
        return DEST_GUID;
    }
    return DEST_UNSUPPORTED;
}

static long CapacityOf(const BcpTargetColumn& col)
{
    // The length limit the plain path enforces before sending, in UTF-16 units for char, varchar,
    // nchar and nvarchar and in bytes for binary and varbinary; -1 for (max), xml and the legacy
    // text, ntext and image types, which have none that matters.

    if (col.maxLength == -1)
        return -1;
    switch (col.systemType)
    {
    case 167: case 175: case 165: case 173:
        return col.maxLength;
    case 231: case 239:
        return col.maxLength / 2;
    }
    return -1;
}

static bool IsCodePageText(const BcpTargetColumn& col)
{
    // Whether a column stores text in its collation's code page: char, varchar and text.

    return col.systemType == 35 || col.systemType == 167 || col.systemType == 175;
}

static bool TakesOnlyAscii(const BcpLoad& load, const BcpTargetColumn& col)
{
    // Whether the driver can send only ASCII text to a column: one with a UTF-8 collation, before
    // Driver 17.4, the first to convert text to UTF-8 for the server.  Older drivers send other
    // text as bytes the server rejects.

    return IsCodePageText(col) && col.codePage == 65001 && load.cnxn->bcp->driverVersion < 1704;
}

static bool NamesEqual(const SQLWCHAR* a, const SQLWCHAR* b, bool foldAsciiCase)
{
    for (; *a && *b; ++a, ++b)
    {
        SQLWCHAR ca = *a, cb = *b;
        if (foldAsciiCase)
        {
            if (ca >= 'A' && ca <= 'Z') ca = (SQLWCHAR)(ca + 32);
            if (cb >= 'A' && cb <= 'Z') cb = (SQLWCHAR)(cb + 32);
        }
        if (ca != cb)
            return false;
    }
    return *a == 0 && *b == 0;
}

static int FindTargetColumn(const BcpTarget& target, const char* name)
{
    // Finds the target column a listed name refers to: an exact match, else, in a database that
    // compares identifiers ignoring case, the only match that differs in ASCII case.  A name that
    // matches only by folding other letters is left unmatched, so the plain path resolves it.
    // Returns -1 if there is none, -2 on allocation failure.

    SQLWCHAR* wname = BcpWideFromUtf8(name);
    if (!wname)
        return -2;
    int exact = -1, folded = -1, nfolded = 0;
    for (int i = 0; i < target.ncols && exact < 0; ++i)
    {
        if (NamesEqual(target.cols[i].name, wname, false))
            exact = i;
        else if (target.caseInsensitive && NamesEqual(target.cols[i].name, wname, true))
        {
            folded = i;
            ++nfolded;
        }
    }
    PyMem_Free(wname);
    if (exact >= 0)
        return exact;
    return nfolded == 1 ? folded : -1;
}

static bool IsBindable(const BcpTargetColumn& col)
{
    return !col.identity && !col.computed && DestinationOf(col) != DEST_UNSUPPORTED;
}

static int MapColumns(BcpLoad& load)
{
    // Maps the INSERT's values to target columns as the INSERT itself would.
    //
    // A column list names its columns; the unlisted ones are left for the server to fill in
    // (identity, computed, DEFAULT or NULL) exactly as for the INSERT.  Without a list the values
    // go to every column except identity and computed ones, which is how T-SQL reads a positional
    // INSERT.  Anything the INSERT would reject is left to the plain path to report.
    //
    // Unbound columns before the last bound one need nothing, but BCP requires the columns after it
    // bound, so those become filler columns bound to NULL, which the server fills in the same way
    // (see ChooseKeepNulls for columns with a DEFAULT).
    //
    // Returns 1 if mapped, 0 to fall back, -1 on allocation failure (Python exception set).

    const BcpInsert& ins = load.insert;
    const BcpTarget& target = load.target;
    load.plans = (ColumnPlan*)PyMem_Calloc((size_t)ins.nmarkers, sizeof(ColumnPlan));
    if (!load.plans)
    {
        PyErr_NoMemory();
        return -1;
    }

    int n = 0;
    if (ins.nnames)
    {
        if (ins.nnames != ins.nmarkers)
            return 0;
        for (int i = 0; i < ins.nnames; ++i)
        {
            int t = FindTargetColumn(target, ins.names[i]);
            if (t == -2)
                return -1;
            if (t < 0 || !IsBindable(target.cols[t]))
                return 0;
            for (int j = 0; j < n; ++j)
                if (load.plans[j].ordinal == t + 1)
                    return 0;
            load.plans[n].target = &target.cols[t];
            load.plans[n++].ordinal = t + 1;
        }
    }
    else
    {
        for (int t = 0; t < target.ncols; ++t)
        {
            const BcpTargetColumn& col = target.cols[t];
            if (col.identity || col.computed)
                continue;
            if (n == ins.nmarkers || DestinationOf(col) == DEST_UNSUPPORTED)
                return 0;
            load.plans[n].target = &col;
            load.plans[n++].ordinal = t + 1;
        }
        if (n != ins.nmarkers)
            return 0;
    }
    int last = 0;
    for (int i = 0; i < n; ++i)
    {
        load.plans[i].destination = DestinationOf(*load.plans[i].target);
        load.plans[i].capacity = CapacityOf(*load.plans[i].target);
        load.plans[i].asciiText = TakesOnlyAscii(load, *load.plans[i].target);
        if (load.plans[i].ordinal > last)
            last = load.plans[i].ordinal;
    }
    load.ncols = n;
    load.nfill = target.ncols - last;
    return 1;
}

static bool ChooseKeepNulls(BcpLoad& load)
{
    // Decides whether to set BCPKEEPNULLS.  With it, a NULL bound to a column with a DEFAULT is
    // stored as NULL, as an INSERT stores an explicit NULL; without it BCP stores the default, as
    // the INSERT does for a column it leaves out.  It only affects columns with a default, so it is
    // cleared when a filler column has one, which is only safe if no value column with a default
    // receives a NULL.
    //
    // Returns false to fall back.

    bool fillerDefault = false;
    for (int t = load.target.ncols - load.nfill; t < load.target.ncols; ++t)
        fillerDefault = fillerDefault || load.target.cols[t].hasDefault;
    if (!fillerDefault)
        return true;
    for (int i = 0; i < load.ncols; ++i)
        if (load.plans[i].target->hasDefault && (load.plans[i].classes & VAL_NONE))
            return false;
    load.keepNulls = false;
    return true;
}

static bool ReadEntryField(PyObject* entry, Py_ssize_t i, long* value)
{
    PyObject* item = PyTuple_GET_ITEM(entry, i);
    if (!PyLong_Check(item) || PyBool_Check(item))
        return false;
    int overflow = 0;
    *value = PyLong_AsLongAndOverflow(item, &overflow);
    return !overflow;
}

static int EntryKind(long type, long size, long digits)
{
    // The kind of a (type, size, digits) entry, or -1 for one the path does not reproduce.  The
    // driver ignores the size and digits of bit, bigint, double and date entries, and the digits of
    // an nvarchar entry, whose size must be what the plain path can bind (0 for max).  A timestamp
    // entry is taken only as datetime2(7), which leaves a datetime's microseconds intact.

    switch (type)
    {
    case SQL_WVARCHAR:
        return size >= 0 && size <= 4000 ? ENTRY_TEXT : -1;
    case SQL_BIT:
        return ENTRY_BIT;
    case SQL_BIGINT:
        return ENTRY_BIGINT;
    case SQL_DOUBLE:
        return ENTRY_DOUBLE;
    case SQL_NUMERIC:
    case SQL_DECIMAL:
        return size >= 1 && size <= 38 && digits >= 0 && digits <= size ? ENTRY_NUMERIC : -1;
    case SQL_TYPE_TIMESTAMP:
        return size == 27 && digits == 7 ? ENTRY_TIMESTAMP : -1;
    case SQL_TYPE_DATE:
        return ENTRY_DATE;
    }
    return -1;
}

static bool IsMultibyteCodePage(int codePage)
{
    // The multi-byte code pages of SQL Server collations: UTF-8 and the four double-byte ones.

    return codePage == 65001 || codePage == 932 || codePage == 936 || codePage == 949 || codePage == 950;
}

static void MapExactChars(ColumnPlan& plan)
{
    // Records the characters a single-byte code page holds exactly, those its 256 bytes decode to,
    // as a bitmap over the BMP for EncodesExactly to look up.  A multi-byte code page, or one
    // without a Python codec, gets none, and its values are encoded one by one instead.

    const int codePage = plan.target->codePage;
    if (IsMultibyteCodePage(codePage))
        return;
    char codec[16];
    snprintf(codec, sizeof(codec), "cp%d", codePage);
    char bytes[256];
    for (int b = 0; b < 256; ++b)
        bytes[b] = (char)b;
    Object chars(PyUnicode_Decode(bytes, 256, codec, "replace"));
    plan.exactChars = chars.IsValid() ? (uint32_t*)PyMem_Calloc(65536 / 32, sizeof(uint32_t)) : 0;
    if (!plan.exactChars)
    {
        PyErr_Clear();
        return;
    }
    for (Py_ssize_t i = 0; i < PyUnicode_GET_LENGTH(chars.Get()); ++i)
    {
        const Py_UCS4 ch = PyUnicode_READ_CHAR(chars.Get(), i);
        if (ch != 0xFFFD && ch <= 0xFFFF)
            plan.exactChars[ch / 32] |= 1u << (ch % 32);
    }
}

static bool ReadEntries(BcpLoad& load, PyObject* sizes)
{
    // Records each parameter's setinputsizes entry on its column.  An entry may be None, or a
    // 3-tuple of ints the path reproduces (see EntryKind); a parameter beyond the list has none.
    //
    // Returns false to fall back, for any other entry or entries that are not a tuple or list.

    if (!sizes)
        return true;
    if (!PyTuple_Check(sizes) && !PyList_Check(sizes))
        return false;
    const Py_ssize_t nsizes = PySequence_Fast_GET_SIZE(sizes);
    for (int i = 0; i < load.ncols && i < nsizes; ++i)
    {
        PyObject* entry = PySequence_Fast_GET_ITEM(sizes, i);
        if (entry == Py_None)
            continue;
        long type, size, digits;
        if (!PyTuple_Check(entry) || PyTuple_GET_SIZE(entry) != 3 || !ReadEntryField(entry, 0, &type) ||
            !ReadEntryField(entry, 1, &size) || !ReadEntryField(entry, 2, &digits))
            return false;
        ColumnPlan& plan = load.plans[i];
        plan.entry = EntryKind(type, size, digits);
        if (plan.entry < 0)
            return false;
        plan.entrySize = size;
        plan.entryDigits = digits;
        if (plan.entry == ENTRY_TEXT && IsCodePageText(*plan.target))
            MapExactChars(plan);
    }
    return true;
}

static unsigned ClassOf(PyObject* cell)
{
    // The class of a cell's value, or 0 for a value the path leaves to the plain path.  A Decimal
    // subclass is one: its __format__ and as_tuple, which the plain path reads, can disagree.

    if (cell == Py_None)
        return VAL_NONE;
    if (PyBool_Check(cell))
        return VAL_BOOL;
    if (PyLong_Check(cell))
    {
        int overflow = 0;
        PyLong_AsLongLongAndOverflow(cell, &overflow);
        return overflow ? 0 : VAL_INT;
    }
    if (PyFloat_Check(cell))
        return VAL_FLOAT;
    if (PyUnicode_Check(cell))
        return VAL_STR;
    if (PyBytes_Check(cell) || PyByteArray_Check(cell))
        return VAL_BYTES;
    if (PyDateTime_Check(cell))
        return VAL_DATETIME;
    if (PyDate_Check(cell))
        return VAL_DATE;
    if (PyTime_Check(cell))
        return VAL_TIME;
    PyObject* cls = 0;
    if (IsInstanceForThread(cell, "decimal", "Decimal", &cls) && cls)
    {
        const bool exact = Py_TYPE(cell) == (PyTypeObject*)cls;
        Py_DECREF(cls);
        return exact ? VAL_DECIMAL : 0;
    }
    PyErr_Clear();
    if (IsInstanceForThread(cell, "uuid", "UUID", &cls) && cls)
    {
        Py_DECREF(cls);
        return VAL_UUID;
    }
    PyErr_Clear();
    return 0;
}

static unsigned Classify(ColumnPlan& plan, PyObject* cell)
{
    // Classifies a cell, reusing the column's last class when the type repeats (ints are range-checked each time).

    if (Py_TYPE(cell) == plan.lastType && plan.lastClass != VAL_INT)
        return plan.lastClass;
    plan.lastType = Py_TYPE(cell);
    plan.lastClass = ClassOf(cell);
    return plan.lastClass;
}

static bool IsRow(PyObject* row, int ncols)
{
    return (PyTuple_Check(row) || PyList_Check(row)) && PySequence_Fast_GET_SIZE(row) == ncols;
}

static Py_ssize_t Utf16Length(PyObject* s)
{
    // The length of a str in UTF-16 code units, as the plain path measures it.

    const Py_ssize_t n = PyUnicode_GET_LENGTH(s);
    if (PyUnicode_KIND(s) != PyUnicode_4BYTE_KIND)
        return n;
    const Py_UCS4* data = PyUnicode_4BYTE_DATA(s);
    Py_ssize_t units = n;
    for (Py_ssize_t i = 0; i < n; ++i)
        units += data[i] > 0xFFFF;
    return units;
}

static long IntTextLength(PyObject* cell)
{
    // The number of characters an int (already known to fit 64 bits) takes as decimal text.

    long long v = PyLong_AsLongLong(cell);
    long n = v < 0 ? 2 : 1;
    unsigned long long u = v < 0 ? 0ULL - (unsigned long long)v : (unsigned long long)v;
    while (u >= 10)
    {
        u /= 10;
        ++n;
    }
    return n;
}

static Py_ssize_t MaxEncodedLength(PyObject* s, int codePage)
{
    // The most bytes a str can take in a multi-byte code page: exactly its UTF-8 length for a UTF-8
    // collation, and for the double-byte ones two bytes for each UTF-16 unit outside ASCII.  -1 for
    // a single-byte code page, which takes at most a byte for each UTF-16 unit.

    if (!IsMultibyteCodePage(codePage))
        return -1;
    const Py_ssize_t n = PyUnicode_GET_LENGTH(s);
    Py_ssize_t bytes = 0;
    for (Py_ssize_t i = 0; i < n; ++i)
    {
        const Py_UCS4 ch = PyUnicode_READ_CHAR(s, i);
        if (ch < 0x80)
            bytes += 1;
        else if (codePage != 65001)
            bytes += ch > 0xFFFF ? 4 : 2;
        else
            bytes += ch < 0x800 ? 2 : (ch > 0xFFFF ? 4 : 3);
    }
    return bytes;
}

static bool FitsColumnBytes(const ColumnPlan& plan, PyObject* s)
{
    // Whether a str fits a char or varchar column in bytes.  In a multi-byte code page a value can
    // have no more characters than the column yet more bytes, which the server rejects but the
    // driver quietly cuts short.  ASCII takes a byte a character in every code page.

    if (!IsCodePageText(*plan.target) || PyUnicode_IS_ASCII(s))
        return true;
    return MaxEncodedLength(s, plan.target->codePage) <= plan.capacity;
}

static bool FitsCapacity(const ColumnPlan& plan, PyObject* cell, unsigned cls)
{
    // Returns false where a value's length means the plain path would not store what BCP would:
    // text or bytes longer than the column, which the plain path rejects but the driver quietly
    // trims of trailing spaces or zero bytes (or, in a multi-byte code page, cuts short, see
    // FitsColumnBytes), and a number wider as text than its text column, which the plain path
    // truncates but BCP rejects.  A double can take 24 characters as text.

    switch (cls)
    {
    case VAL_STR:
        return plan.destination != DEST_CHAR ||
               (Utf16Length(cell) <= plan.capacity && FitsColumnBytes(plan, cell));
    case VAL_BYTES:
        return plan.destination != DEST_BINARY ||
               (PyBytes_Check(cell) ? PyBytes_GET_SIZE(cell) : PyByteArray_GET_SIZE(cell)) <= plan.capacity;
    case VAL_INT:
        return plan.destination != DEST_CHAR || IntTextLength(cell) <= plan.capacity;
    case VAL_FLOAT:
        return plan.destination != DEST_CHAR || plan.capacity >= 24;
    }
    return true;
}

static int HexDigit(Py_UCS1 c)
{
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
    if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
    return -1;
}

static bool ParseGuidText(PyObject* s, unsigned char* guid)
{
    // Parses a str in the one form the plain path stores in a uniqueidentifier column,
    // xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx in either case, into the column's byte order (that of
    // uuid.UUID.bytes_le).  The plain path rejects every other form (braces, no hyphens, padding),
    // so those are left to it.  `guid` may be null to only check the form.

    static const int byteOrder[16] = { 3, 2, 1, 0, 5, 4, 7, 6, 8, 9, 10, 11, 12, 13, 14, 15 };
    if (PyUnicode_KIND(s) != PyUnicode_1BYTE_KIND || PyUnicode_GET_LENGTH(s) != 36)
        return false;
    const Py_UCS1* text = PyUnicode_1BYTE_DATA(s);
    unsigned char bytes[16];
    int n = 0;
    for (int i = 0; i < 36;)
    {
        if (i == 8 || i == 13 || i == 18 || i == 23)
        {
            if (text[i++] != '-')
                return false;
            continue;
        }
        const int high = HexDigit(text[i]), low = HexDigit(text[i + 1]);
        if (high < 0 || low < 0)
            return false;
        bytes[n++] = (unsigned char)(high << 4 | low);
        i += 2;
    }
    if (guid)
        for (int k = 0; k < 16; ++k)
            guid[k] = bytes[byteOrder[k]];
    return true;
}

static bool IsTwoDigitsBelow(const Py_UCS1* text, int limit)
{
    return text[0] >= '0' && text[0] <= '9' && text[1] >= '0' && text[1] <= '9' &&
           (text[0] - '0') * 10 + (text[1] - '0') < limit;
}

static bool IsTimeText(PyObject* s, int scale)
{
    // Whether a str is time text the plain path stores exactly in a time column of the given scale
    // and the driver's BCP conversion accepts as is: HH:MM:SS with an optional fraction of no more
    // digits than the scale, the form str(datetime.time) takes and SQLAlchemy binds.  The plain path
    // rejects a longer fraction, which does not fit the column's size, and out-of-range fields.

    if (PyUnicode_KIND(s) != PyUnicode_1BYTE_KIND)
        return false;
    const Py_ssize_t n = PyUnicode_GET_LENGTH(s);
    const Py_UCS1* text = PyUnicode_1BYTE_DATA(s);
    if (n < 8 || text[2] != ':' || text[5] != ':' || !IsTwoDigitsBelow(text, 24) ||
        !IsTwoDigitsBelow(text + 3, 60) || !IsTwoDigitsBelow(text + 6, 60))
        return false;
    if (n == 8)
        return true;
    if (text[8] != '.' || n == 9 || n - 9 > scale)
        return false;
    for (Py_ssize_t i = 9; i < n; ++i)
        if (text[i] < '0' || text[i] > '9')
            return false;
    return true;
}

static bool IsStorableAsDate(PyObject* cell)
{
    // Whether the plain path stores a datetime in a date column: when its hours, minutes and seconds
    // are zero, ignoring the microseconds and tzinfo.  It rejects any other time of day, and SQLAlchemy
    // binds a date for such a column as a datetime at midnight.

    return PyDateTime_DATE_GET_HOUR(cell) == 0 && PyDateTime_DATE_GET_MINUTE(cell) == 0 &&
           PyDateTime_DATE_GET_SECOND(cell) == 0;
}

static bool HasPlainPathForm(const ColumnPlan& plan, PyObject* cell, unsigned cls)
{
    // Returns false for a value the plain path rejects in its column, or would store differently,
    // because of its form rather than its type: a str in a uniqueidentifier column that is not a
    // canonical GUID, a str in a time column that is not time text (see IsTimeText), or a datetime
    // with a time of day in a date column, which the server truncates to its date only when it
    // arrives as a timestamp entry.

    if (plan.destination == DEST_GUID && cls == VAL_STR)
        return ParseGuidText(cell, 0);
    if (plan.destination == DEST_TIME && cls == VAL_STR)
        return IsTimeText(cell, plan.target->scale);
    if (plan.destination == DEST_DATE && cls == VAL_DATETIME)
        return plan.entry == ENTRY_TIMESTAMP || IsStorableAsDate(cell);
    return true;
}

static bool EncodesExactly(const ColumnPlan& plan, PyObject* s)
{
    // Whether the code page of a char, varchar or text column holds every character of a str
    // exactly.  Under an nvarchar entry the server converts text to that code page itself, and its
    // substitutes for characters the code page lacks differ from the driver's best-fit mapping
    // (U+2009 becomes '?' rather than a space in code page 1252).  ASCII is held exactly by every
    // code page; other characters are looked up in the column's exactChars, or for a multi-byte
    // code page found by encoding the value.

    if (!IsCodePageText(*plan.target) || PyUnicode_IS_ASCII(s))
        return true;
    if (plan.exactChars)
    {
        const unsigned kind = PyUnicode_KIND(s);
        const void* data = PyUnicode_DATA(s);
        const Py_ssize_t n = PyUnicode_GET_LENGTH(s);
        for (Py_ssize_t i = 0; i < n; ++i)
        {
            const Py_UCS4 ch = PyUnicode_READ(kind, data, i);
            if (ch > 0xFFFF || !((plan.exactChars[ch / 32] >> (ch % 32)) & 1))
                return false;
        }
        return true;
    }
    char codec[16];
    if (plan.target->codePage == 65001)
        snprintf(codec, sizeof(codec), "utf-8");
    else
        snprintf(codec, sizeof(codec), "cp%d", plan.target->codePage);
    Object encoded(PyUnicode_AsEncodedString(s, codec, "strict"));
    if (!encoded.IsValid())
        PyErr_Clear();
    return encoded.IsValid();
}

static bool FitsEntry(const ColumnPlan& plan, PyObject* cell, unsigned cls)
{
    // Whether a str fits its nvarchar entry, which the plain path binds with room for only that
    // many UTF-16 units and rejects anything longer (an entry of 0 is nvarchar(max)), and is text
    // the server and the driver both convert exactly (see EncodesExactly).

    if (plan.entry != ENTRY_TEXT || cls != VAL_STR)
        return true;
    return (plan.entrySize == 0 || Utf16Length(cell) <= plan.entrySize) && EncodesExactly(plan, cell);
}

static bool FitsColumn(const ColumnPlan& plan, PyObject* cell, unsigned cls)
{
    // Whether a value fits its column and its entry (see FitsCapacity and FitsEntry), and is
    // ASCII if it is text for a column that takes only that (see TakesOnlyAscii).

    return (plan.capacity < 0 || FitsCapacity(plan, cell, cls)) && FitsEntry(plan, cell, cls) &&
           (!plan.asciiText || cls != VAL_STR || PyUnicode_IS_ASCII(cell));
}

static bool ScanRows(BcpLoad& load)
{
    // Scans every row once before anything is sent, recording the classes of value in each column.
    // Each value is read afresh and held while it is checked, as the checks can run Python code (a
    // first import of decimal, say) that lets another thread change the row.
    //
    // Returns false if a row is not a tuple or list of the right length, or holds a value BCP
    // cannot send as the plain path would (an int beyond 64 bits, an unsupported type, a
    // value that does not fit its column or its entry, see FitsColumn, or one whose form
    // the plain path rejects, see HasPlainPathForm).  Filling a row checks its values
    //         again, as Python code run meanwhile can change them.

    const Py_ssize_t nrows = PyTuple_GET_SIZE(load.rows.Get());
    for (Py_ssize_t r = 0; r < nrows; ++r)
    {
        PyObject* row = PyTuple_GET_ITEM(load.rows.Get(), r);
        for (int i = 0; i < load.ncols; ++i)
        {
            if (!IsRow(row, load.ncols))
                return false;
            Object cell(Py_NewRef(PySequence_Fast_GET_ITEM(row, i)));
            ColumnPlan& plan = load.plans[i];
            unsigned cls = Classify(plan, cell);
            if (!cls || !FitsColumn(plan, cell, cls) || !HasPlainPathForm(plan, cell, cls))
                return false;
            plan.classes |= cls;
        }
    }
    return true;
}

static int ChooseUntypedHostType(int destination, unsigned classes)
{
    // Picks the host type for a column without a setinputsizes entry from its destination and the
    // classes of value it holds.
    //
    // Only pairs whose driver conversion stores what the plain fast path stores are allowed (see
    // test_bcp_matches_plain_path); text goes as UTF-16 (SQLNCHAR) because the driver reads
    // SQLCHARACTER data in the client's ANSI code page.  SQLCHARACTER is used only for ASCII text
    // the path formats itself, Decimals and dates and times shaped to the destination's precision,
    // and for time text it has checked (see IsTimeText).
    //
    // Returns the host type, or 0 to fall back.

    const unsigned v = classes & ~VAL_NONE;
    if (!v)
        return SQLCHARACTER;
    const bool onlyIntegers = !(v & ~(VAL_INT | VAL_BOOL));

    switch (destination)
    {
    case DEST_CHAR:
        if (v == VAL_STR || v == (VAL_STR | VAL_INT))
            return SQLNCHAR;
        if (v == VAL_INT)
            return SQLINT8;
        if (v == VAL_BOOL)
            return SQLBIT;
        if (v == VAL_FLOAT)
            return SQLFLT8;
        return 0;
    case DEST_XML:
        return v == VAL_STR ? SQLNCHAR : 0;
    case DEST_BINARY:
        return v == VAL_BYTES ? SQLBINARY : 0;
    case DEST_INTEGER:
        if (onlyIntegers)
            return SQLINT8;
        if (v == VAL_FLOAT)
            return SQLFLT8;
        if (!(v & ~(VAL_DECIMAL | VAL_INT)))
            return SQLCHARACTER;
        return 0;
    case DEST_BIT:
        if (onlyIntegers)
            return SQLINT8;
        return v == VAL_FLOAT ? SQLFLT8 : 0;
    case DEST_FLOAT:
        if (onlyIntegers)
            return SQLINT8;
        return !(v & ~(VAL_FLOAT | VAL_INT | VAL_BOOL)) ? SQLFLT8 : 0;
    case DEST_DECIMAL:
        if (v == VAL_INT)
            return SQLINT8;
        if (v == VAL_FLOAT)
            return SQLFLT8;
        return !(v & ~(VAL_DECIMAL | VAL_INT)) ? SQLCHARACTER : 0;
    case DEST_MONEY:
        if (v == VAL_INT)
            return SQLINT8;
        return !(v & ~(VAL_DECIMAL | VAL_INT)) ? SQLCHARACTER : 0;
    case DEST_TIME:
        return !(v & ~(VAL_TIME | VAL_DATETIME | VAL_STR)) ? SQLCHARACTER : 0;
    case DEST_DATE:
    case DEST_DATETIME2:
    case DEST_DATETIMEOFFSET:
    case DEST_DATETIME:
    case DEST_SMALLDATETIME:
        return !(v & ~(VAL_DATE | VAL_DATETIME)) ? SQLCHARACTER : 0;
    case DEST_GUID:
        return !(v & ~(VAL_UUID | VAL_STR)) ? SQLUNIQUEID : 0;
    }
    return 0;
}

static bool IsTemporal(int destination)
{
    switch (destination)
    {
    case DEST_DATE: case DEST_TIME: case DEST_DATETIME2: case DEST_DATETIMEOFFSET:
    case DEST_DATETIME: case DEST_SMALLDATETIME:
        return true;
    }
    return false;
}

static int EntryHostType(const ColumnPlan& plan, unsigned v)
{
    // Picks the host type for a column whose parameter has a setinputsizes entry, from the classes
    // of value other than None it holds.  The plain path sends each value as the entry's type and
    // the server converts it to the column's, so only values of the entry's own kind are allowed,
    // and only into columns whose server conversion the path reproduces (see
    // test_bcp_matches_plain_path_with_input_sizes):
    //
    //   - text as UTF-16 into char, varchar, nchar and nvarchar, as without an entry, once the scan
    //     has checked the code page of a char or varchar column holds it exactly (see
    //     EncodesExactly);
    //   - bool into bit, and bigint into the integer types, decimal, money, float and real;
    //   - double into float and real, the integer types (truncated toward zero), decimal (rounded
    //     from its exact binary value) and bit;
    //   - numeric into decimal and money (rounded half away from zero), the integer types
    //     (truncated toward zero) and float;
    //   - timestamp into the date and time types, rounded from all seven digits;
    //   - date into the date and time types other than time.
    //
    // A number into bit stores 1 when it is not zero.
    //
    // Returns the host type, or 0 to fall back.

    const int dest = plan.destination;
    switch (plan.entry)
    {
    case ENTRY_TEXT:
        return v == VAL_STR && dest == DEST_CHAR ? SQLNCHAR : 0;
    case ENTRY_BIT:
        return v == VAL_BOOL && dest == DEST_BIT ? SQLBIT : 0;
    case ENTRY_BIGINT:
        if (v != VAL_INT)
            return 0;
        if (dest == DEST_BIT)
            return SQLBIT;
        return dest == DEST_INTEGER || dest == DEST_DECIMAL || dest == DEST_MONEY || dest == DEST_FLOAT ? SQLINT8 : 0;
    case ENTRY_DOUBLE:
        if (v != VAL_FLOAT)
            return 0;
        switch (dest)
        {
        case DEST_BIT:
            return SQLBIT;
        case DEST_INTEGER:
            return SQLINT8;
        case DEST_DECIMAL:
            return SQLCHARACTER;
        case DEST_FLOAT:
            return plan.target->systemType == 59 ? SQLFLT4 : SQLFLT8;
        }
        return 0;
    case ENTRY_NUMERIC:
        if (v != VAL_DECIMAL)
            return 0;
        switch (dest)
        {
        case DEST_BIT:
            return SQLBIT;
        case DEST_INTEGER:
        case DEST_DECIMAL:
        case DEST_MONEY:
            return SQLCHARACTER;
        case DEST_FLOAT:
            return plan.target->systemType == 62 ? SQLFLT8 : 0;
        }
        return 0;
    case ENTRY_TIMESTAMP:
        return !(v & ~(VAL_DATETIME | VAL_DATE)) && IsTemporal(dest) ? SQLCHARACTER : 0;
    case ENTRY_DATE:
        return v == VAL_DATE && IsTemporal(dest) && dest != DEST_TIME ? SQLCHARACTER : 0;
    }
    return 0;
}

static unsigned EntryClass(int entry)
{
    // The class of value an entry's own type is sent for.

    switch (entry)
    {
    case ENTRY_TEXT:
        return VAL_STR;
    case ENTRY_BIT:
        return VAL_BOOL;
    case ENTRY_BIGINT:
        return VAL_INT;
    case ENTRY_DOUBLE:
        return VAL_FLOAT;
    case ENTRY_NUMERIC:
        return VAL_DECIMAL;
    case ENTRY_TIMESTAMP:
        return VAL_DATETIME;
    case ENTRY_DATE:
        return VAL_DATE;
    }
    return 0;
}

static int ChooseEntryHostType(const ColumnPlan& plan, unsigned classes)
{
    // The host type for a column with an entry (see EntryHostType).  The server converts even a
    // NULL from its entry's type, and rejects one it has no implicit conversion for (nvarchar into
    // binary, or date into int), so a column of NULLs takes an nvarchar entry into anything but a
    // binary column, and any other entry only where a value of the entry's own kind may go.

    const unsigned v = classes & ~VAL_NONE;
    if (v)
        return EntryHostType(plan, v);
    if (plan.entry == ENTRY_TEXT)
        return plan.destination != DEST_BINARY ? SQLCHARACTER : 0;
    return EntryHostType(plan, EntryClass(plan.entry)) ? SQLCHARACTER : 0;
}

static int ChooseHostType(const ColumnPlan& plan, unsigned classes)
{
    // The host type for a column, or 0 to fall back.

    return plan.entry == ENTRY_NONE ? ChooseUntypedHostType(plan.destination, classes)
                                    : ChooseEntryHostType(plan, classes);
}

static int PlanColumns(BcpLoad& load)
{
    // Sets up a column per plan, then the NULL filler columns.  Variable-length columns take a
    // 4-byte length prefix, except (max) columns, which need an 8-byte prefix and, because the
    // driver reads a zero-length 8-byte prefix as 64KB, every length passed to bcp_collen as well.
    //
    // Returns 1 if every column has a host type, 0 to fall back, -1 on allocation failure.

    load.cols = (BcpCol*)PyMem_Calloc((size_t)(load.ncols + load.nfill), sizeof(BcpCol));
    if (!load.cols)
    {
        PyErr_NoMemory();
        return -1;
    }
    for (int f = 0; f < load.nfill; ++f)
    {
        BcpCol* c = &load.cols[load.ncols + f];
        c->ordinal = load.target.ncols - load.nfill + f + 1;
        c->hostType = SQLCHARACTER;
        c->prefix = load.target.cols[c->ordinal - 1].maxLength == -1 ? 8 : 4;
        if (!BcpAllocColumn(c))
            return -1;
        WriteLittleEndian(c->scratch, ~0ULL, c->prefix);
    }
    for (int i = 0; i < load.ncols; ++i)
    {
        const ColumnPlan& plan = load.plans[i];
        BcpCol* c = &load.cols[i];
        c->ordinal = plan.ordinal;
        c->hostType = ChooseHostType(plan, plan.classes);
        if (!c->hostType)
            return 0;
        const bool fixed = c->hostType == SQLBIT || c->hostType == SQLINT8 || c->hostType == SQLFLT8 ||
                           c->hostType == SQLFLT4 || c->hostType == SQLUNIQUEID;
        const bool unlimited = plan.target->maxLength == -1;
        c->prefix = fixed ? 0 : (unlimited ? 8 : 4);
        c->setsCollen = !fixed && unlimited;
        if (!BcpAllocColumn(c))
            return -1;
    }
    return 1;
}

static bool UnexpectedValue(PyObject* cell)
{
    PyErr_Format(PyExc_TypeError, "unexpected %.100s value in a BCP column; the row changed while it was being sent",
                 Py_TYPE(cell)->tp_name);
    return false;
}

static bool PutAscii(Connection* cnxn, BcpCol* c, const char* text, Py_ssize_t n)
{
    // ASCII text the path formats itself, for a SQLCHARACTER or SQLNCHAR column.

    if (c->hostType == SQLNCHAR)
        return BcpPutWidened(cnxn, c, (const unsigned char*)text, n);
    return BcpPutBytes(cnxn, c, text, n);
}

static bool PutIntText(Connection* cnxn, BcpCol* c, PyObject* cell)
{
    long long v = PyLong_AsLongLong(cell);
    if (v == -1 && PyErr_Occurred())
        return false;
    char buf[24];
    int n = snprintf(buf, sizeof(buf), "%lld", v);
    return PutAscii(cnxn, c, buf, n);
}

static bool LoadStillOpen(const BcpLoad& load)
{
    // Python code run while filling a row (a Decimal subclass's __format__, a tzinfo's utcoffset)
    // can close the cursor or the connection, either of which ends the load: the plain path cannot carry on
    // either, and nothing may touch a closed connection's handle or BCP state.

    if (!load.cursor->cnxn)
    {
        PyErr_SetString(ProgrammingError, "The cursor was closed while BCP was sending rows.");
        return false;
    }
    if (load.cnxn->hdbc && load.cnxn->bcp)
        return true;
    PyErr_SetString(ProgrammingError, "The connection was closed while BCP was sending rows.");
    return false;
}

static bool IsDecimal(BcpLoad& load, PyObject* value)
{
    // Whether a value is a decimal.Decimal, not a subclass, which ClassOf leaves to the plain path.

    return Py_TYPE(value) == (PyTypeObject*)load.decimalType.Get();
}

static bool DecimalFitsNumericStruct(BcpLoad& load, PyObject* cell, bool* zero)
{
    // Whether a Decimal is one the plain path's SQL_NUMERIC_STRUCT can hold, raising as that path
    // does if not: a non-zero value needs a digit within 38 places and at most 38 whole digits, and
    // a zero at most 32767 places.  It is checked before formatting, which would otherwise build
    // text as long as the exponent.  `*zero` says the value is zero.

    const int nonzero = PyObject_IsTrue(cell);
    if (nonzero < 0)
        return false;
    Object adjusted(PyObject_CallMethodNoArgs(cell, load.adjustedName));
    if (!adjusted.IsValid())
        return false;
    int overflow = 0;
    const long long e = PyLong_AsLongLongAndOverflow(adjusted, &overflow);
    if (e == -1 && PyErr_Occurred())
        return false;
    *zero = !nonzero;
    const char* error = 0;
    if (*zero)
        error = overflow < 0 || (!overflow && e < -32767)
            ? "Cannot bind a Decimal with more than 32767 digits after the decimal point" : 0;
    else if (overflow > 0 || (!overflow && e > 37))
        error = "Numeric overflow";
    else if (overflow < 0 || e < -32767)
        error = "Cannot bind a Decimal with more than 32767 digits after the decimal point";
    else if (e < -38)
        error = "Converting decimal loses precision";
    if (error)
        RaiseErrorV(0, ProgrammingError, "%s", error);
    return !error;
}

static bool PlainPathBindsDecimalText(const char* text, Py_ssize_t n)
{
    // Whether the plain path binds a Decimal with this fixed-point text, raising as it does if not:
    // NaN and the infinities have no digits, and more than 32767 places, which the exponent gives
    // before trailing zeros are dropped, do not fit a SQLSMALLINT scale.

    const char* end = text + n;
    const char* p = text + (n > 0 && text[0] == '-');
    if (p == end || *p < '0' || *p > '9')
    {
        RaiseErrorV(0, ProgrammingError, "%s", p < end && *p == 's' ? "Cannot bind a Decimal signaling NaN"
            : "Decimal NaN and Infinity cannot be used with fast_executemany or table-valued parameters");
        return false;
    }
    const char* point = (const char*)memchr(text, '.', (size_t)n);
    if (point && end - point - 1 > 32767)
    {
        RaiseErrorV(0, ProgrammingError, "Cannot bind a Decimal with more than 32767 digits after the decimal point");
        return false;
    }
    return true;
}

static bool GetDecimalText(BcpLoad& load, PyObject* cell, Object& text, const char** chars, Py_ssize_t* n)
{
    // A Decimal as exact fixed-point text without its fraction's trailing zeros, keeping every digit
    // whatever the thread's decimal context, as the plain path does, and a zero as 0.  `text` owns
    // the characters, of which `*n` are the value's.

    if (!IsDecimal(load, cell))
        return UnexpectedValue(cell);
    bool zero = false;
    if (!DecimalFitsNumericStruct(load, cell, &zero))
        return false;
    if (zero)
    {
        *chars = "0";
        *n = 1;
        return true;
    }
    text = PyObject_Format(cell, load.decimalFormat);
    if (!text.IsValid() || !LoadStillOpen(load))
        return false;
    *chars = PyUnicode_AsUTF8AndSize(text, n);
    if (!*chars || !PlainPathBindsDecimalText(*chars, *n))
        return false;
    *n = BcpTrimFractionZeros(*chars, *n);
    return true;
}

static bool PutDecimalText(BcpLoad& load, BcpCol* c, PyObject* cell)
{
    Object text;
    const char* chars = 0;
    Py_ssize_t n = 0;
    return GetDecimalText(load, cell, text, &chars, &n) && PutAscii(load.cnxn, c, chars, n);
}

static bool PutEntryDecimal(BcpLoad& load, const ColumnPlan& plan, BcpCol* c, PyObject* cell)
{
    // A Decimal under a numeric entry, after the plain path's checks against that entry (see
    // BcpFitsNumericEntry), converted as the server converts it: for a decimal or money column
    // rounded half away from zero to the column's scale (4 for money), for an integer column
    // truncated toward zero, for a float column the correctly rounded double, and for a bit column 1
    // unless it is zero.  NaN and the infinities raise.

    Object text;
    const char* chars = 0;
    Py_ssize_t n = 0;
    BcpDecimalParts d;
    if (!GetDecimalText(load, cell, text, &chars, &n) || !BcpSplitDecimalText(chars, n, d) ||
        !BcpFitsNumericEntry(d, plan.entrySize, plan.entryDigits))
        return false;
    if (c->hostType == SQLBIT)
    {
        const unsigned char b = d.nwhole > 0 || d.nfraction > 0;
        return BcpPutFixed(load.cnxn, c, &b);
    }
    if (c->hostType == SQLFLT8)
    {
        double value = PyOS_string_to_double(chars, 0, 0);
        if (value == -1.0 && PyErr_Occurred())
            return false;
        if (value == 0)
            value = 0;
        return BcpPutFixed(load.cnxn, c, &value);
    }
    const int scale = plan.destination == DEST_DECIMAL ? plan.target->scale : (plan.destination == DEST_MONEY ? 4 : 0);
    char buf[96];
    return PutAscii(load.cnxn, c, buf, BcpShapeNumericText(d, scale, plan.destination != DEST_INTEGER, buf));
}

static bool PutBit(BcpLoad& load, const ColumnPlan& plan, BcpCol* c, PyObject* cell)
{
    // A value for a SQLBIT column: a bool, or under a bigint, double or numeric entry a number of
    // that kind, which the server stores as 1 unless it is zero.  A non-finite double raises, as the
    // server rejects it.

    unsigned char b;
    switch (plan.entry)
    {
    case ENTRY_BIGINT:
    {
        if (!PyLong_Check(cell) || PyBool_Check(cell))
            return UnexpectedValue(cell);
        const long long v = PyLong_AsLongLong(cell);
        if (v == -1 && PyErr_Occurred())
            return false;
        b = v != 0;
        break;
    }
    case ENTRY_DOUBLE:
    {
        if (!PyFloat_Check(cell))
            return UnexpectedValue(cell);
        const double d = PyFloat_AS_DOUBLE(cell);
        if (!std::isfinite(d))
            return BcpRaiseOutOfRange();
        b = d != 0;
        break;
    }
    case ENTRY_NUMERIC:
        return PutEntryDecimal(load, plan, c, cell);
    default:
        if (!PyBool_Check(cell))
            return UnexpectedValue(cell);
        b = cell == Py_True;
    }
    return BcpPutFixed(load.cnxn, c, &b);
}

static bool SuitsHostType(const ColumnPlan& plan, const BcpCol* c, unsigned cls);

static bool PutGuid(BcpLoad& load, const ColumnPlan& plan, BcpCol* c, PyObject* cell)
{
    // A uuid.UUID or canonical GUID str for a SQLUNIQUEID column, as the 16 bytes the plain path
    // sends: a UUID's bytes_le, which can run Python code in a subclass.  A bytes_le that is not 16
    // bytes raises, where the plain path would copy 16 bytes from whatever it was given.

    unsigned char guid[16];
    if (PyUnicode_Check(cell))
        return SuitsHostType(plan, c, VAL_STR) && ParseGuidText(cell, guid) ? BcpPutFixed(load.cnxn, c, guid)
                                                                                 : UnexpectedValue(cell);
    const unsigned cls = ClassOf(cell);
    if (!cls || !SuitsHostType(plan, c, cls))
        return UnexpectedValue(cell);
    Object bytesLe(PyObject_GetAttrString(cell, "bytes_le"));
    if (!bytesLe.IsValid() && PyErr_ExceptionMatches(PyExc_AttributeError))
    {
        PyErr_Clear();
        return UnexpectedValue(cell);
    }
    if (!bytesLe.IsValid() || !LoadStillOpen(load))
        return false;
    if (!PyBytes_Check(bytesLe.Get()) || PyBytes_GET_SIZE(bytesLe.Get()) != 16)
    {
        PyErr_SetString(PyExc_TypeError, "UUID.bytes_le must be 16 bytes");
        return false;
    }
    return BcpPutFixed(load.cnxn, c, PyBytes_AS_STRING(bytesLe.Get()));
}

static bool SuitsHostType(const ColumnPlan& plan, const BcpCol* c, unsigned cls)
{
    // Whether a value of class `cls` would still have given the column its host type.

    return ChooseHostType(plan, plan.classes | cls) == c->hostType;
}

static bool FillText(BcpLoad& load, const ColumnPlan& plan, BcpCol* c, PyObject* cell)
{
    // A value for a SQLCHARACTER column, as text the path formats or has checked.  A row can change
    // while it is being sent, so each value must still suit the column's host type and have a form
    // the plain path stores, or the call raises.

    if (PyBool_Check(cell))
        return UnexpectedValue(cell);
    if (PyLong_Check(cell))
        return SuitsHostType(plan, c, VAL_INT) ? PutIntText(load.cnxn, c, cell) : UnexpectedValue(cell);
    if (PyFloat_Check(cell))
    {
        if (!SuitsHostType(plan, c, VAL_FLOAT))
            return UnexpectedValue(cell);
        char buf[96];
        const int n = BcpFormatDoubleAsDecimal(PyFloat_AS_DOUBLE(cell), plan.target->scale, buf);
        return n >= 0 && PutAscii(load.cnxn, c, buf, n);
    }
    if (PyUnicode_Check(cell))
    {
        if (plan.destination != DEST_TIME || !SuitsHostType(plan, c, VAL_STR) || !IsTimeText(cell, plan.target->scale))
            return UnexpectedValue(cell);
        return PutAscii(load.cnxn, c, (const char*)PyUnicode_1BYTE_DATA(cell), PyUnicode_GET_LENGTH(cell));
    }
    if (PyDateTime_Check(cell) || PyDate_Check(cell) || PyTime_Check(cell))
    {
        const unsigned cls = PyDateTime_Check(cell) ? VAL_DATETIME : (PyDate_Check(cell) ? VAL_DATE : VAL_TIME);
        if (!SuitsHostType(plan, c, cls) || !HasPlainPathForm(plan, cell, cls))
            return UnexpectedValue(cell);
        char buf[48];
        const int n = BcpFormatTemporal(buf, sizeof(buf), cell, cls, plan.destination, plan.target->scale,
                                        plan.entry == ENTRY_TIMESTAMP);
        return n >= 0 && LoadStillOpen(load) && PutAscii(load.cnxn, c, buf, n);
    }
    if (!SuitsHostType(plan, c, VAL_DECIMAL))
        return UnexpectedValue(cell);
    if (plan.entry == ENTRY_NUMERIC)
        return PutEntryDecimal(load, plan, c, cell);
    return PutDecimalText(load, c, cell);
}

static bool PutStr(Connection* cnxn, const ColumnPlan& plan, BcpCol* c, PyObject* s)
{
    // A str for a SQLNCHAR column.  For a zero-length value the driver stores the previous row's
    // value in a char(n) column, which pads with spaces anyway, so an empty string goes there as one
    // space, which stores the same.

    if (PyUnicode_GET_LENGTH(s) == 0 && plan.target->systemType == 175)
        return BcpPutWidened(cnxn, c, (const unsigned char*)" ", 1);
    return BcpPutWideStr(cnxn, c, s);
}

static bool FillCell(BcpLoad& load, const ColumnPlan& plan, BcpCol* c, PyObject* cell)
{
    // Fills one cell.  A None swapped in after the scan raises where the bulk copy runs without
    // KEEPNULLS and the column has a default, which the server would store in place of the NULL.

    Connection* cnxn = load.cnxn;
    if (cell == Py_None)
        return load.keepNulls || !plan.target->hasDefault ? BcpPutNull(cnxn, c) : UnexpectedValue(cell);

    switch (c->hostType)
    {
    case SQLBIT:
        return PutBit(load, plan, c, cell);
    case SQLINT8:
    {
        long long v;
        if (plan.entry == ENTRY_DOUBLE)
        {
            if (!PyFloat_Check(cell))
                return UnexpectedValue(cell);
            if (!BcpTruncateDouble(PyFloat_AS_DOUBLE(cell), &v))
                return false;
        }
        else if (PyBool_Check(cell) && SuitsHostType(plan, c, VAL_BOOL))
            v = cell == Py_True;
        else if (PyLong_Check(cell) && !PyBool_Check(cell) && SuitsHostType(plan, c, VAL_INT) &&
                 FitsColumn(plan, cell, VAL_INT))
        {
            v = PyLong_AsLongLong(cell);
            if (v == -1 && PyErr_Occurred())
                return false;
        }
        else
            return UnexpectedValue(cell);
        return BcpPutFixed(cnxn, c, &v);
    }
    case SQLFLT8:
    {
        if (plan.entry == ENTRY_NUMERIC)
            return PutEntryDecimal(load, plan, c, cell);
        double d;
        if (PyFloat_Check(cell))
            d = PyFloat_AS_DOUBLE(cell);
        else if (PyBool_Check(cell) && SuitsHostType(plan, c, VAL_BOOL))
            d = cell == Py_True;
        else if (PyLong_Check(cell) && !PyBool_Check(cell) && SuitsHostType(plan, c, VAL_INT))
        {
            d = PyLong_AsDouble(cell);
            if (d == -1.0 && PyErr_Occurred())
                return false;
        }
        else
            return UnexpectedValue(cell);
        return BcpPutFixed(cnxn, c, &d);
    }
    case SQLFLT4:
    {
        float f;
        if (!PyFloat_Check(cell))
            return UnexpectedValue(cell);
        return BcpNarrowDouble(PyFloat_AS_DOUBLE(cell), &f) && BcpPutFixed(cnxn, c, &f);
    }
    case SQLBINARY:
        if (!(PyBytes_Check(cell) || PyByteArray_Check(cell)) || !FitsColumn(plan, cell, VAL_BYTES))
            return UnexpectedValue(cell);
        if (PyBytes_Check(cell))
            return BcpPutBytes(cnxn, c, PyBytes_AS_STRING(cell), PyBytes_GET_SIZE(cell));
        return BcpPutBytes(cnxn, c, PyByteArray_AS_STRING(cell), PyByteArray_GET_SIZE(cell));
    case SQLNCHAR:
        if (PyUnicode_Check(cell) && FitsColumn(plan, cell, VAL_STR))
            return PutStr(cnxn, plan, c, cell);
        if (PyLong_Check(cell) && !PyBool_Check(cell) && plan.entry == ENTRY_NONE && SuitsHostType(plan, c, VAL_INT) &&
            FitsColumn(plan, cell, VAL_INT))
            return PutIntText(cnxn, c, cell);
        return UnexpectedValue(cell);
    case SQLUNIQUEID:
        return PutGuid(load, plan, c, cell);
    }
    return FillText(load, plan, c, cell);
}

static bool ExecuteDirect(HDBC hdbc, const char16_t* sql)
{
    HSTMT hstmt = SQL_NULL_HANDLE;
    if (!SQL_SUCCEEDED(SQLAllocHandle(SQL_HANDLE_STMT, hdbc, &hstmt)))
        return false;
    SQLRETURN rc;
    Py_BEGIN_ALLOW_THREADS
    rc = SQLExecDirectW(hstmt, (SQLWCHAR*)sql, SQL_NTS);
    Py_END_ALLOW_THREADS
    SQLFreeHandle(SQL_HANDLE_STMT, hstmt);
    return SQL_SUCCEEDED(rc);
}

static bool BeginLoadTransaction(Connection* cnxn, LoadTransaction& txn)
{
    // Starts the load's transaction.  In manual-commit mode the savepoint was already set by the
    // catalog query in PrepareLoad, saving a round trip.

    if (cnxn->nAutoCommit == SQL_AUTOCOMMIT_ON)
    {
        txn.autocommitSuspended = BcpSetAutocommit(cnxn->hdbc, false);
        return txn.autocommitSuspended;
    }
    txn.savepoint = true;
    return true;
}

static bool CommitLoadBatch(Connection* cnxn, const LoadTransaction& txn)
{
    // Commits a completed batch in autocommit mode; in manual-commit mode it stays in the caller's transaction.

    return !txn.autocommitSuspended || BcpEndTransaction(cnxn->hdbc, true);
}

static bool FinishLoadTransaction(Connection* cnxn, LoadTransaction& txn)
{
    if (!txn.autocommitSuspended)
        return true;
    if (!BcpEndTransaction(cnxn->hdbc, true))
        return false;
    txn.autocommitSuspended = false;
    BcpSetAutocommit(cnxn->hdbc, true);
    return true;
}

static void RollbackLoadTransaction(Connection* cnxn, LoadTransaction& txn)
{
    // Undoes what the load sent and restores autocommit.  A savepoint that no longer exists (the
    // error aborted the whole transaction, as with XACT_ABORT ON) leaves nothing more to undo.

    if (txn.autocommitSuspended)
    {
        BcpEndTransaction(cnxn->hdbc, false);
        BcpSetAutocommit(cnxn->hdbc, true);
        txn.autocommitSuspended = false;
    }
    if (txn.savepoint)
    {
        ExecuteDirect(cnxn->hdbc, u"IF XACT_STATE() = 1 ROLLBACK TRANSACTION pyodbc_bcp");
        txn.savepoint = false;
    }
}

static bool AbandonLoad(BcpLoad& load, LoadTransaction& txn, const char* function)
{
    // Reports a failure after rows may have been sent: raises (from the driver diagnostics unless a
    // Python exception is already set), closes the bulk copy and rolls back everything it sent.
    // The diagnostics are read before bcp_done, which clears them.

    Connection* cnxn = load.cnxn;
    if (!PyErr_Occurred())
        RaiseErrorFromHandle(cnxn, function, cnxn->hdbc, SQL_NULL_HANDLE);
    if (!cnxn->hdbc || !cnxn->bcp)
        return true;
    Py_BEGIN_ALLOW_THREADS
    cnxn->bcp->procs.bcp_done(cnxn->hdbc);
    Py_END_ALLOW_THREADS
    RollbackLoadTransaction(cnxn, txn);
    return true;
}

static bool StartBulkCopy(BcpLoad& load, Cursor* cur, LoadTransaction& txn)
{
    // Starts the bulk copy and binds the columns.  Nothing has been sent yet, so on failure the
    // session is closed, the transaction undone and the call falls back to the plain path.

    Connection* cnxn = load.cnxn;
    const BcpProcs procs = cnxn->bcp->procs;
    load.tableName = BcpQuotedTableName(load.insert);
    if (!load.tableName)
        return false;
    SQLRETURN rc;
    Py_BEGIN_ALLOW_THREADS
    rc = procs.bcp_initW(cnxn->hdbc, load.tableName, 0, 0, DB_IN);
    Py_END_ALLOW_THREADS
    if (rc != SUCCEED)
        return false;

    bool ok = (!load.keepNulls || procs.bcp_control(cnxn->hdbc, BCPKEEPNULLS, (void*)(uintptr_t)1) == SUCCEED)
           && procs.bcp_control(cnxn->hdbc, BCPHINTS,
                                (void*)(cur->bcp_tablock ? "CHECK_CONSTRAINTS,FIRE_TRIGGERS,TABLOCK"
                                                         : "CHECK_CONSTRAINTS,FIRE_TRIGGERS")) == SUCCEED;
    for (int i = 0; ok && i < load.ncols + load.nfill; ++i)
        ok = BcpBindColumn(cnxn, &load.cols[i]);
    if (!ok)
    {
        Py_BEGIN_ALLOW_THREADS
        procs.bcp_done(cnxn->hdbc);
        Py_END_ALLOW_THREADS
    }
    return ok;
}

static bool SendRows(BcpLoad& load, Cursor* cur, LoadTransaction& txn, long long* copied)
{
    // Sends every row, batching every cur->bcp_batch_rows rows, and finishes the bulk copy.  Python
    // code can run whenever a reference is dropped, so the connection is checked before each cell
    // and before each row is sent.
    //
    // Returns true on success with *copied set; false with an error raised and the load undone.

    Connection* cnxn = load.cnxn;
    const BcpProcs procs = cnxn->bcp->procs;
    const Py_ssize_t nrows = PyTuple_GET_SIZE(load.rows.Get());
    const long batchRows = cur->bcp_batch_rows;
    long unbatched = 0;
    SQLRETURN rc;
    DBINT count;

    *copied = 0;
    for (Py_ssize_t r = 0; r < nrows; ++r)
    {
        PyObject* row = PyTuple_GET_ITEM(load.rows.Get(), r);
        for (int i = 0; i < load.ncols; ++i)
        {
            if (!LoadStillOpen(load))
                return !AbandonLoad(load, txn, "bcp_sendrow");
            if (!IsRow(row, load.ncols))
            {
                PyErr_SetString(PyExc_TypeError, "a row changed length while it was being sent by BCP");
                return !AbandonLoad(load, txn, "bcp_sendrow");
            }
            Object cell(PySequence_Fast_GET_ITEM(row, i));
            Py_INCREF(cell.Get());
            if (!FillCell(load, load.plans[i], &load.cols[i], cell))
                return !AbandonLoad(load, txn, "bcp_collen");
        }
        if (!LoadStillOpen(load))
            return !AbandonLoad(load, txn, "bcp_sendrow");
        Py_BEGIN_ALLOW_THREADS
        rc = procs.bcp_sendrow(cnxn->hdbc);
        Py_END_ALLOW_THREADS
        if (rc != SUCCEED)
            return !AbandonLoad(load, txn, "bcp_sendrow");

        if (batchRows > 0 && ++unbatched == batchRows)
        {
            Py_BEGIN_ALLOW_THREADS
            count = procs.bcp_batch(cnxn->hdbc);
            Py_END_ALLOW_THREADS
            if (count < 0)
                return !AbandonLoad(load, txn, "bcp_batch");
            if (!CommitLoadBatch(cnxn, txn))
                return !AbandonLoad(load, txn, "SQLEndTran");
            *copied += count;
            unbatched = 0;
        }
    }

    Py_BEGIN_ALLOW_THREADS
    count = procs.bcp_done(cnxn->hdbc);
    Py_END_ALLOW_THREADS
    if (count < 0)
    {
        RaiseErrorFromHandle(cnxn, "bcp_done", cnxn->hdbc, SQL_NULL_HANDLE);
        RollbackLoadTransaction(cnxn, txn);
        return false;
    }
    *copied += count;
    if (*copied != nrows)
    {
        PyErr_Format(PyExc_RuntimeError, "BCP copied %lld of %zd rows", *copied, nrows);
        RollbackLoadTransaction(cnxn, txn);
        return false;
    }
    if (!FinishLoadTransaction(cnxn, txn))
    {
        RaiseErrorFromHandle(cnxn, "SQLEndTran", cnxn->hdbc, SQL_NULL_HANDLE);
        RollbackLoadTransaction(cnxn, txn);
        return false;
    }
    return true;
}

static int PrepareLoad(BcpLoad& load, PyObject* pSql, PyObject* param_seq, PyObject* inputSizes)
{
    // Prepares a load: parses the INSERT, loads the destination columns, maps the parameters and
    // their setinputsizes entries (`inputSizes`, null if none) to columns, scans the rows and picks
    // host types, all before anything is sent.  A table with an enabled INSERT trigger
    // is left to the plain path: a trigger that rolls back a bulk copy run inside a transaction
    // leaves the driver unable to use the connection again.  So is a call during which the rows'
    // Python code opened a BCP session or changed autocommit, on which the catalog query's
    // savepoint was decided; closing the connection or the cursor raises.
    //
    // Returns 1 to go ahead, 0 to fall back to the plain path, -1 on error (Python exception set).

    Connection* cnxn = load.cnxn;

    Py_ssize_t sqlLen = 0;
    const char* sql = PyUnicode_AsUTF8AndSize(pSql, &sqlLen);
    if (!sql)
    {
        PyErr_Clear();
        return 0;
    }
    if ((Py_ssize_t)strlen(sql) != sqlLen)
        return 0;
    int r = BcpParseInsert(sql, &load.insert);
    if (r <= 0)
        return r;
    load.insertParsed = true;

    if (!BcpEnsureLoaded(cnxn))
        return PyErr_Occurred() ? -1 : 0;
    if (cnxn->bcp->sessionOpen || !BcpIsEnabled(cnxn->hdbc))
        return 0;

    const bool manualCommit = cnxn->nAutoCommit == SQL_AUTOCOMMIT_OFF;
    if ((r = BcpLoadTarget(cnxn, load.insert, manualCommit, &load.target)) <= 0)
        return r;
    if (load.target.hasInsertTrigger)
        return 0;
    if ((r = MapColumns(load)) <= 0)
        return r;
    if (!ReadEntries(load, inputSizes))
        return 0;

    load.rows = PySequence_Tuple(param_seq);
    if (!load.rows.IsValid())
        return -1;
    if (!ScanRows(load) || !ChooseKeepNulls(load))
        return 0;
    if ((r = PlanColumns(load)) <= 0)
        return r;

    load.decimalType = GetClassForThread("decimal", "Decimal");
    load.decimalFormat = PyUnicode_FromString("f");
    load.adjustedName = PyUnicode_InternFromString("adjusted");
    if (!load.decimalType.IsValid() || !load.decimalFormat.IsValid() || !load.adjustedName.IsValid() ||
        !LoadStillOpen(load))
        return -1;
    return !cnxn->bcp->sessionOpen && (cnxn->nAutoCommit == SQL_AUTOCOMMIT_OFF) == manualCommit;
}

static bool SnapshotSizes(PyObject* inputSizes, Object& sizes)
{
    // A snapshot of the cursor's setinputsizes entries, a tuple or list, for the load to read while
    // the GIL is released: true with `*sizes` null if there are none, false for entries of another
    // kind, which the path leaves to the plain path.

    if (!inputSizes)
        return true;
    if (PyTuple_Check(inputSizes))
        sizes = Py_NewRef(inputSizes);
    else if (PyList_Check(inputSizes))
        sizes = PyList_AsTuple(inputSizes);
    else
        return false;
    return true;
}

bool BcpExecuteMany(Cursor* cur, PyObject* pSql, PyObject* param_seq)
{
    if (!cur->use_bcp_fast || !PyUnicode_Check(pSql))
        return false;

    BcpLoad load(cur);
    if (!SnapshotSizes(cur->inputsizes, load.sizes))
        return false;
    if (cur->inputsizes && !load.sizes.IsValid())
        return true;
    int prepared = PrepareLoad(load, pSql, param_seq, load.sizes.Get());
    if (prepared <= 0)
        return prepared < 0;

    LoadTransaction txn = {false, false};
    if (!BeginLoadTransaction(load.cnxn, txn))
        return false;
    load.MarkSession(txn.autocommitSuspended);
    if (!StartBulkCopy(load, cur, txn))
    {
        RollbackLoadTransaction(load.cnxn, txn);
        return PyErr_Occurred() != 0;
    }

    long long copied = 0;
    if (SendRows(load, cur, txn, &copied))
        cur->rowcount = (int)copied;
    return true;
}
