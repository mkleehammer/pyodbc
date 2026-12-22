
// Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
// documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
// rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
// permit persons to whom the Software is furnished to do so.
//
// THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
// WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS
// OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
// OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

#ifndef CONNECTION_H
#define CONNECTION_H

struct Cursor;

extern PyTypeObject ConnectionType;

struct TextEnc;

// Connection.decimal_mode: how DECIMAL and NUMERIC columns are read.
enum
{
    // Into a SQL_NUMERIC_STRUCT, falling back to text for drivers that can't.
    DECIMAL_MODE_BINARY,

    // As text with no grouping separators: a sign, digits, and at most one decimal point,
    // which can be '.' or ',', or NaN or [-]Infinity.  Anything else raises.
    DECIMAL_MODE_TEXT,

    // As text cleaned with the decimal separator from setDecimalSeparator, the behavior from
    // before 5.4.  Grouping separators and currency symbols are removed.
    DECIMAL_MODE_LOCALE,
};

struct Connection
{
    PyObject_HEAD

    // Set to SQL_NULL_HANDLE when the connection is closed.
    HDBC hdbc;

    // Will be SQL_AUTOCOMMIT_ON or SQL_AUTOCOMMIT_OFF.
    uintptr_t nAutoCommit;

    // The ODBC version the driver supports, from SQLGetInfo(DRIVER_ODBC_VER).  This is set after connecting.
    char odbc_major;
    char odbc_minor;

    // The escape character from SQLGetInfo.  This is not initialized until requested, so this may be zero!
    PyObject* searchescape;

    // Will be true if SQLDescribeParam is supported.  If false, we'll have to guess but the user will not be able
    // to insert NULLs into binary columns.
    bool supports_describeparam;

    // How DECIMAL and NUMERIC columns are read: one of the DECIMAL_MODE_ values.
    int decimal_mode;

    // The column size of datetime columns, obtained from SQLGetInfo(), used to determine the datetime precision.
    int datetime_precision;

    // Initial buffer allocation size for ReadVarColumn
    // Any integer greater than 0 overrides the default value of 4096
    // < 1 means use columnSize * cbElement + cbNullTeminator from the column descriptor,
    // up to a ceiling of 32 MB. See https://github.com/mkleehammer/pyodbc/issues/1071.
    Py_ssize_t readvar_initsize;

    // The connection timeout in seconds.
    long timeout;

    // Pointer connection attributes may require that the pointed-to object be kept
    // valid until some unspecified time in the future, so keep them here for now.
    PyObject* attrs_before;

    TextEnc sqlchar_enc;        // encoding used when reading SQL_CHAR data
    TextEnc sqlwchar_enc;       // encoding used when reading SQL_WCHAR data
    TextEnc unicode_enc;        // encoding used when writing unicode strings

    TextEnc metadata_enc;
    // Used when reading column names for Cursor.description.  I originally thought I could use
    // the TextEncs above based on whether I called SQLDescribeCol vs SQLDescribeColW.
    // Unfortunately it looks like PostgreSQL and MySQL (and probably others) ignore the ODBC
    // specification regarding encoding everywhere *except* in these functions - SQLDescribeCol
    // seems to always return UTF-16LE by them regardless of the connection settings.

    long maxwrite;
    // Used to override varchar_maxlength, etc.  Those are initialized from
    // SQLGetTypeInfo but some drivers (e.g. psqlodbc) return almost arbitrary
    // values (like 255 chars) leading to very slow insert performance (lots of
    // small calls to SQLPutData).  If this is zero the values from
    // SQLGetTypeInfo are used.  Otherwise this value is used.

    // These are copied from cnxn info for performance and convenience.

    int varchar_maxlength;
    int wvarchar_maxlength;
    int binary_maxlength;

    SQLLEN GetMaxLength(SQLSMALLINT ctype) const
    {
        assert(ctype == SQL_C_BINARY || ctype == SQL_C_WCHAR || ctype == SQL_C_CHAR);
        if (maxwrite != 0)
            return maxwrite;
        if (ctype == SQL_C_BINARY)
            return binary_maxlength;
        if (ctype == SQL_C_WCHAR)
            return wvarchar_maxlength;
        return varchar_maxlength;
    }

    bool need_long_data_len;

    // Flag for drivers which report the number of bytes in the returned diagnostic message
    // from a call to SQLGetDiagRecW() rather than the number of characters, as required
    // by ODBC. See https://github.com/mkleehammer/pyodbc/issues/489.
    bool compat_diagrec_byte_length;

    // If true (default), parameterized Cursor.execute() binds parameters and calls
    // SQLExecDirect instead of SQLPrepare + SQLExecute when SQLDescribeParam is not needed.
    bool exec_direct;

    PyObject* map_sqltype_to_converter;
    // If converters are defined, this will be a dictionary mapping from the SQLTYPE cast to an
    // int (because types can be negative) to the converter function.
    //
    // Unfortunately each lookup requires creating a Python object.  To bypass this when output
    // converters are not used, we keep this pointer null until the first converter is added,
    // which is fast to check.

    PyThread_type_lock handle_lock;
    // Held while this connection's handle, or a statement handle of one of its cursors, is
    // freed, and while Cursor.cancel calls SQLCancel.  cancel() is called from another thread
    // than the one using the cursor, and this stops it from using a handle that is being freed.
    //
    // Only ODBC calls are made while it is held, never Python code, and the GIL is released
    // before waiting for it.  So a thread holding it never waits for anything that waits for
    // it, and it cannot deadlock.  It is null only if Connection_New failed.
};

inline void AcquireHandleLock(Connection* cnxn)
{
    // Call with the GIL held.  If another thread has the lock, the GIL is released while
    // waiting for it, so anything read before this call must be checked again after it.
    if (!cnxn->handle_lock)
        return;
    if (!PyThread_acquire_lock(cnxn->handle_lock, NOWAIT_LOCK))
    {
        Py_BEGIN_ALLOW_THREADS
        PyThread_acquire_lock(cnxn->handle_lock, WAIT_LOCK);
        Py_END_ALLOW_THREADS
    }
}

inline void ReleaseHandleLock(Connection* cnxn)
{
    if (cnxn->handle_lock)
        PyThread_release_lock(cnxn->handle_lock);
}

#define Connection_Check(op) PyObject_TypeCheck(op, &ConnectionType)
#define Connection_CheckExact(op) (Py_TYPE(op) == &ConnectionType)

/*
 * Used by the module's connect function to create new connection objects.  If unable to connect to the database, an
 * exception is set and zero is returned.
 */
PyObject* Connection_New(PyObject* pConnectString, bool fAutoCommit, long timeout, bool fReadOnly,
                         PyObject* attrs_before, PyObject* encoding, SQLUSMALLINT driver_completion);

/*
 * Used by the Cursor to implement commit and rollback.
 */
PyObject* Connection_endtrans(Connection* cnxn, SQLSMALLINT type);

PyObject* Connection_GetConverter(Connection* cnxn, SQLSMALLINT type);

#endif
