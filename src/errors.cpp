
#include "pyodbc.h"
#include "wrapper.h"
#include "textenc.h"
#include "connection.h"
#include "errors.h"
#include "pyodbcmodule.h"

// Exceptions

struct SqlStateMapping
{
    char* prefix;
    size_t prefix_len;
    PyObject** pexc_class;      // Note: Double indirection (pexc_class) necessary because the pointer values are not
                                // initialized during startup
};

static const struct SqlStateMapping sql_state_mapping[] =
{
    { "01002", 5, &OperationalError },
    { "07002", 5, &ProgrammingError },
    { "08001", 5, &OperationalError },
    { "08003", 5, &OperationalError },
    { "08004", 5, &OperationalError },
    { "08007", 5, &OperationalError },
    { "08S01", 5, &OperationalError },
    { "0A000", 5, &NotSupportedError },
    { "28000", 5, &InterfaceError },
    { "40002", 5, &IntegrityError },
    { "22",    2, &DataError },
    { "23",    2, &IntegrityError },
    { "24",    2, &ProgrammingError },
    { "25",    2, &ProgrammingError },
    { "42",    2, &ProgrammingError },
    { "HY001", 5, &OperationalError },
    { "HY014", 5, &OperationalError },
    { "HYT00", 5, &OperationalError },
    { "HYT01", 5, &OperationalError },
    { "IM001", 5, &InterfaceError },
    { "IM002", 5, &InterfaceError },
    { "IM003", 5, &InterfaceError },
};


static PyObject* ExceptionFromSqlState(const char* sqlstate)
{
    // Returns the appropriate Python exception class given a SQLSTATE value.

    if (sqlstate && *sqlstate)
    {
        for (size_t i = 0; i < _countof(sql_state_mapping); i++)
            if (memcmp(sqlstate, sql_state_mapping[i].prefix, sql_state_mapping[i].prefix_len) == 0)
                return *sql_state_mapping[i].pexc_class;
    }

    return Error;
}


PyObject* RaiseErrorV(const char* sqlstate, PyObject* exc_class, const char* format, ...)
{
    PyObject *pAttrs = 0, *pError = 0;

    // This replaces any exception already set, as PyErr_SetString does.  Creating the new
    // exception below calls Python code, which must not be called with an exception set.
    PyErr_Clear();

    if (!sqlstate || !*sqlstate)
        sqlstate = "HY000";

    if (!exc_class)
        exc_class = ExceptionFromSqlState(sqlstate);

    // Note: Don't use any native strprintf routines.  With Py_ssize_t, we need "%zd", but VC .NET doesn't support it.
    // PyUnicode_FromFormatV already takes this into account.

    va_list marker;
    va_start(marker, format);
    PyObject* pMsg = PyUnicode_FromFormatV(format, marker);
    va_end(marker);
    if (!pMsg)
    {
        PyErr_NoMemory();
        return 0;
    }

    // Create an exception with a 'sqlstate' attribute (set to None if we don't have one) whose 'args' attribute is a
    // tuple containing the message and sqlstate value.  The 'sqlstate' attribute ensures it is easy to access in
    // Python (and more understandable to the reader than ex.args[1]), but putting it in the args ensures it shows up
    // in logs because of the default repr/str.

    pAttrs = Py_BuildValue("(Os)", pMsg, sqlstate);
    if (pAttrs)
    {
        pError = PyObject_CallObject(exc_class, pAttrs);
        if (pError)
            RaiseErrorFromException(pError);
    }

    Py_DECREF(pMsg);
    Py_XDECREF(pAttrs);
    Py_XDECREF(pError);

    return 0;
}


bool HasSqlState(PyObject* ex, const char* szSqlState)
{
  // Returns true if `ex` is an exception and has the given SQLSTATE.  It is safe to pass 0 for
  // `ex`.

  if (!ex)
    return false;

  Object args(PyObject_GetAttrString(ex, "args"));
  if (!args)
    return false;

  Object sqlstate(PySequence_GetItem(args, 1));
  if (!sqlstate || !PyBytes_Check(sqlstate))
    return false;

  const char* sz = PyBytes_AsString(sqlstate);
  return (sz && _strcmpi(sz, szSqlState) == 0);
}


static PyObject* GetError(const char* sqlstate, PyObject* exc_class, PyObject* pMsg)
{
    // pMsg
    //   The error message.  This function takes ownership of this object, so we'll free it if we fail to create an
    //   error.

    PyObject *pSqlState=0, *pAttrs=0, *pError=0;

    if (!sqlstate || !*sqlstate)
        sqlstate = "HY000";

    if (!exc_class)
        exc_class = ExceptionFromSqlState(sqlstate);

    pAttrs = PyTuple_New(2);
    if (!pAttrs)
    {
        Py_DECREF(pMsg);
        return 0;
    }

    PyTuple_SetItem(pAttrs, 1, pMsg); // pAttrs now owns the pMsg reference; steals a reference, does not increment

    pSqlState = PyUnicode_FromString(sqlstate);
    if (!pSqlState)
    {
        Py_DECREF(pAttrs);
        return 0;
    }

    PyTuple_SetItem(pAttrs, 0, pSqlState); // pAttrs now owns the pSqlState reference

    pError = PyObject_CallObject(exc_class, pAttrs); // pError will incref pAttrs

    Py_XDECREF(pAttrs);

    return pError;
}


static const char* DEFAULT_ERROR = "The driver did not supply an error!";

PyObject* RaiseErrorFromHandle(Connection *conn, const char* szFunction, HDBC hdbc, HSTMT hstmt)
{
    // The exception is "set" in the interpreter.  This function returns 0 so this can be used in a return statement.

    PyObject* pError = GetErrorFromHandle(conn, szFunction, hdbc, hstmt);

    if (pError)
    {
        RaiseErrorFromException(pError);
        Py_DECREF(pError);
    }

    return 0;
}


void ReadDiagRecs(Connection* conn, HDBC hdbc, HSTMT hstmt, DiagRecs& diag)
{
    // This makes no Python calls and allocates with PyMem_Raw*, so it can run without the GIL.

    diag.recs  = 0;
    diag.count = 0;
    diag.nomem = false;

    SQLSMALLINT nHandleType;
    SQLHANDLE   h;

    if (hstmt != SQL_NULL_HANDLE)
    {
        nHandleType = SQL_HANDLE_STMT;
        h = hstmt;
    }
    else if (hdbc != SQL_NULL_HANDLE)
    {
        nHandleType = SQL_HANDLE_DBC;
        h = hdbc;
    }
    else
    {
        nHandleType = SQL_HANDLE_ENV;
        h = henv;
    }

    // See https://github.com/mkleehammer/pyodbc/issues/489.  conn is null when there is no
    // connection object yet, e.g. a failed SQLDriverConnect.
    bool text_length_in_bytes = conn && conn->compat_diagrec_byte_length;

    // The data is UTF-16, but the buffers have room for a 4-byte SQLWCHAR so that a driver
    // manager using one cannot write past them.
    uint16_t sqlstateT[12];
    SQLSMALLINT msgLen = 1023;
    uint16_t* szMsg = (uint16_t*)PyMem_RawMalloc((msgLen + 1) * sizeof(uint32_t));
    if (!szMsg)
    {
        diag.nomem = true;
        return;
    }

    for (SQLSMALLINT iRecord = 1; ; iRecord++)
    {
        szMsg[0]     = 0;
        sqlstateT[0] = 0;
        SQLINTEGER  nNativeError = 0;
        SQLSMALLINT cchMsg       = 0;

        SQLRETURN ret = SQLGetDiagRecW(nHandleType, h, iRecord, (SQLWCHAR*)sqlstateT, &nNativeError, (SQLWCHAR*)szMsg, msgLen, &cchMsg);
        if (!SQL_SUCCEEDED(ret))
            break;

        // Make sure the text length counts characters, not bytes.
        if (text_length_in_bytes)
            cchMsg /= sizeof(uint16_t);

        // If needed, allocate a bigger error message buffer and retry.  The length is a
        // SQLSMALLINT, so the longest message that can be read is SHRT_MAX - 1 characters.
        if (cchMsg > msgLen - 1 && msgLen < SHRT_MAX)
        {
            SQLSMALLINT newLen = cchMsg < SHRT_MAX ? (SQLSMALLINT)(cchMsg + 1) : (SQLSMALLINT)SHRT_MAX;
            uint16_t* p = (uint16_t*)PyMem_RawRealloc(szMsg, (newLen + 1) * sizeof(uint32_t));
            if (!p)
            {
                diag.nomem = true;
                break;
            }
            szMsg  = p;
            msgLen = newLen;

            ret = SQLGetDiagRecW(nHandleType, h, iRecord, (SQLWCHAR*)sqlstateT, &nNativeError, (SQLWCHAR*)szMsg, msgLen, &cchMsg);
            if (!SQL_SUCCEEDED(ret))
                break;
            if (text_length_in_bytes)
                cchMsg /= sizeof(uint16_t);
        }

        // Don't trust the length beyond the buffer offered: the message is read using it.
        if (cchMsg < 0)
            cchMsg = 0;
        if (cchMsg > msgLen - 1)
            cchMsg = msgLen - 1;

        // Not always NULL terminated (MS Access)
        sqlstateT[5] = 0;

        DiagRec* recs = (DiagRec*)PyMem_RawRealloc(diag.recs, (size_t)(diag.count + 1) * sizeof(DiagRec));
        if (!recs)
        {
            diag.nomem = true;
            break;
        }
        diag.recs = recs;

        DiagRec& rec = recs[diag.count];
        rec.msg = (uint16_t*)PyMem_RawMalloc((size_t)(cchMsg + 1) * sizeof(uint16_t));
        if (!rec.msg)
        {
            diag.nomem = true;
            break;
        }
        memcpy(rec.msg, szMsg, (size_t)cchMsg * sizeof(uint16_t));
        rec.cch    = cchMsg;
        rec.native = nNativeError;
        CopySqlState(sqlstateT, rec.sqlstate);
        diag.count++;

#ifndef _MSC_VER
        // unixODBC + PostgreSQL driver 07.01.0003 (Fedora 8 binaries from RPMs) crash if you
        // call SQLGetDiagRec more than once, so only the first record is read on non-Windows
        // platforms.
        break;
#endif
    }

    PyMem_RawFree(szMsg);
}


void FreeDiagRecs(DiagRecs& diag)
{
    for (int i = 0; i < diag.count; i++)
        PyMem_RawFree(diag.recs[i].msg);
    PyMem_RawFree(diag.recs);
    diag.recs  = 0;
    diag.count = 0;
}


PyObject* GetErrorFromDiagRecs(Connection* conn, const char* szFunction, DiagRecs& diag)
{
    // ODBC can generate a chain of errors which we concatenate into one error message.  We use
    // the SQLSTATE from the first message, which seems to be the most detailed, to determine the
    // class of exception.

    if (diag.count == 0 && diag.nomem)
    {
        FreeDiagRecs(diag);
        PyErr_NoMemory();
        return 0;
    }

    // For now, default to UTF-16 if this is not in the context of a connection.
    // Note that this will not work if the DM is using a different wide encoding (e.g. UTF-32).
    const char* unicode_enc = conn ? conn->metadata_enc.name : ENCSTR_UTF16NE;

    char sqlstate[6] = "";
    Object msg;

    for (int i = 0; i < diag.count; i++)
    {
        DiagRec& rec = diag.recs[i];
        if (rec.cch == 0)
            continue;

        Object msgStr(PyUnicode_Decode((char*)rec.msg, rec.cch * sizeof(uint16_t), unicode_enc, "strict"));
        if (!msgStr)
        {
            // A record that can't be decoded is skipped, but running out of memory is
            // reported rather than replaced by the "no error" message.
            if (PyErr_ExceptionMatches(PyExc_MemoryError))
            {
                FreeDiagRecs(diag);
                return 0;
            }
            PyErr_Clear();
            continue;
        }

        if (!msg)
        {
            // This is the first error message, so save the SQLSTATE for determining the
            // exception class and append the calling function name.
            memcpy(sqlstate, rec.sqlstate, sizeof(sqlstate));
            msg = PyUnicode_FromFormat("[%s] %V (%ld) (%s)", rec.sqlstate, msgStr.Get(), "(null)", (long)rec.native, szFunction);
            if (!msg)
            {
                FreeDiagRecs(diag);
                return 0;
            }
        }
        else
        {
            // This is not the first error message, so append to the existing one.  If that
            // fails, the message so far is used.
            Object more(PyUnicode_FromFormat("; [%s] %V (%ld)", rec.sqlstate, msgStr.Get(), "(null)", (long)rec.native));
            if (!more)
            {
                PyErr_Clear();
                break;
            }

            Object both(PyUnicode_Concat(msg, more));
            if (!both)
            {
                PyErr_Clear();
                break;
            }

            msg = both.Detach();
        }
    }

    FreeDiagRecs(diag);

    if (!msg || PyUnicode_GET_LENGTH(msg.Get()) == 0)
    {
        // This only happens using unixODBC.  (Haven't tried iODBC yet.)  Either the driver or the driver manager is
        // buggy and has signaled a fault without recording error information.
        sqlstate[0] = '\0';
        msg = PyUnicode_FromString(DEFAULT_ERROR);
        if (!msg)
            return 0;
    }

    return GetError(sqlstate, 0, msg.Detach());
}


PyObject* GetErrorFromHandle(Connection *conn, const char* szFunction, HDBC hdbc, HSTMT hstmt)
{
    TRACE("In RaiseError(%s)!\n", szFunction);

    // Creates and returns an exception from ODBC error information.
    //
    // If the function fails, for example, if it runs out of memory, zero is returned.
    //
    // szFunction
    //   The name of the function that failed.  Python generates a useful stack trace, but we often don't know where in
    //   the C++ code we failed.

    DiagRecs diag;
    Py_BEGIN_ALLOW_THREADS
    ReadDiagRecs(conn, hdbc, hstmt, diag);
    Py_END_ALLOW_THREADS

    return GetErrorFromDiagRecs(conn, szFunction, diag);
}


static bool GetSqlState(HSTMT hstmt, char (&szSqlState)[6])
{
    // The buffer length includes the terminator.  Passing 5 lets a driver manager that honors
    // it truncate the SQLSTATE to 4 characters.
    SQLSMALLINT cchMsg;
    SQLRETURN ret;

    memset(szSqlState, 0, sizeof(szSqlState));
    Py_BEGIN_ALLOW_THREADS
    ret = SQLGetDiagField(SQL_HANDLE_STMT, hstmt, 1, SQL_DIAG_SQLSTATE, (SQLCHAR*)szSqlState,
                          sizeof(szSqlState), &cchMsg);
    Py_END_ALLOW_THREADS
    szSqlState[5] = 0;
    return SQL_SUCCEEDED(ret);
}


bool HasSqlState(HSTMT hstmt, const char* szSqlState)
{
    char szActual[6];
    if (!GetSqlState(hstmt, szActual))
        return false;
    return memcmp(szActual, szSqlState, 5) == 0;
}
