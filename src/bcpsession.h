#ifndef BCPSESSION_H
#define BCPSESSION_H

// SQL Server bulk copy (BCP): the driver's entry points, the sessions behind the low-level
// Connection.bcp_* methods, and the column buffers the driver reads each row from.
//
// The entry points are exported by the Microsoft ODBC driver itself rather than the driver
// manager, so they are resolved from the loaded driver at run time and no SQL Server SDK header
// is needed to build.  The constants they take are in dbspecific.h.

struct Connection;

// DBINT is a 32-bit signed integer in the driver: LONG on Windows, INT on Linux.  It must be
// `int` here, not `long`, which is 8 bytes on LP64 platforms.
typedef int DBINT;

struct BcpProcs
{
    // The driver's BCP entry points.

    SQLRETURN (SQL_API *bcp_initW)(HDBC, const SQLWCHAR*, const SQLWCHAR*, const SQLWCHAR*, int);
    SQLRETURN (SQL_API *bcp_bind)(HDBC, const unsigned char*, int, DBINT, const unsigned char*, int, int, int);
    SQLRETURN (SQL_API *bcp_collen)(HDBC, DBINT, int);
    SQLRETURN (SQL_API *bcp_sendrow)(HDBC);
    DBINT     (SQL_API *bcp_batch)(HDBC);
    DBINT     (SQL_API *bcp_done)(HDBC);
    SQLRETURN (SQL_API *bcp_control)(HDBC, int, void*);
};

struct BcpState
{
    // A connection's BCP state, allocated the first time BCP is used.

    bool loaded;
    // False if the driver does not export the BCP API, in which case the rest is unused.

    int driverVersion;
    // The driver's major version times 100 plus its minor version (1704 for 17.4), or 0 if
    // unknown.

    BcpProcs procs;

    bool sessionOpen;
    // True from BcpInit until BcpDone.
    // The fast executemany path also sets it while it loads.

    bool fastLoad;
    // True if the open session belongs to the fast executemany path, which the low-level API
    // leaves alone.

    bool ownsTransaction;
    // In autocommit mode a session runs in its own transaction, committed by each batch, so rows
    // sent since the last batch can be discarded rather than committed.

    bool rowReady;
    // Set by a successful BcpSetRow and cleared by BcpSendRow, so a row is never sent half
    // converted or twice by mistake.

    PyObject* context;
    // The capsule returned by BcpBindColumns.  The connection holds a reference while the session
    // is open so the buffers the driver reads from cannot be freed under it.

    long batchRows;
    long unbatchedRows;

    SQLWCHAR* tableName;
    SQLWCHAR* hints;
    // The strings given to bcp_init and bcp_control, kept until the session ends since the driver
    // may read them later.
};

struct BcpCol
{
    // One bound column: its host type and the buffer the driver reads on each bcp_sendrow.
    //
    // Variable-length values are laid out as a little-endian length prefix of `prefix` bytes
    // followed by the data; a prefix of -1 is NULL.  Fixed-width values (prefix 0) carry no
    // length, so NULL is signalled with bcp_collen and `wasNull` remembers to undo it.  An 8-byte
    // prefix is required for (max) columns, where the driver misreads a zero-length prefix, so
    // `setsCollen` also passes every value's length to bcp_collen.

    int ordinal;
    int hostType;
    int prefix;
    bool setsCollen;
    DBINT fixedSize;
    unsigned char* scratch;
    size_t scratchCap;
    bool wasNull;
};

// Resolves the driver's BCP entry points once per connection.  Returns true if the driver exports
// them; false if not, or on allocation failure (with a Python exception set).
bool BcpEnsureLoaded(Connection* cnxn);

// Returns true if the connection was opened with SQL_COPT_SS_BCP enabled.
bool BcpIsEnabled(HDBC hdbc);

// Frees a connection's BCP state.  Called only once the driver no longer reads the session's
// buffers: after bcp_done, or after the connection is disconnected.
void BcpFreeState(BcpState* state);

// Switches the connection's autocommit mode, leaving the diagnostics on the hdbc on failure.
bool BcpSetAutocommit(HDBC hdbc, bool on);

// Commits or rolls back the connection's transaction, leaving the diagnostics on failure.
bool BcpEndTransaction(HDBC hdbc, bool commit);

// A copy of `s` as NUL-terminated UTF-16 for the driver, freed with PyMem_Free, or null with an
// error raised.  A NUL in `s` raises ValueError, since the driver would stop reading there.
SQLWCHAR* BcpWideCopy(PyObject* s);

// The same copy of a UTF-8 string.
SQLWCHAR* BcpWideFromUtf8(const char* s);

// The low-level API: these carry out the Connection.bcp_* methods of the same names, whose
// docstrings in connection.cpp describe them.  `cnxn` must be open.  They return false, or null,
// with a Python exception set on failure.  `hints` may be None, and `cap` null in BcpBatch.
bool BcpInit(Connection* cnxn, PyObject* table, long batchRows, bool keepNulls, PyObject* hints, long maxErrors);
PyObject* BcpBindColumns(Connection* cnxn, PyObject* types);
bool BcpSetRow(Connection* cnxn, PyObject* cap, PyObject* row);
bool BcpSendRow(Connection* cnxn);
bool BcpBatch(Connection* cnxn, PyObject* cap, DBINT* rows);
bool BcpDone(Connection* cnxn, DBINT* rows);

// Sizes and allocates a column's buffer, returning false with MemoryError set on failure.  The
// caller sets ordinal, hostType, prefix (0 for the fixed-width host types SQLBIT, SQLINT2,
// SQLINT4, SQLINT8, SQLFLT4, SQLFLT8 and SQLUNIQUEID; 4 or 8 otherwise) and setsCollen.
bool BcpAllocColumn(BcpCol* c);

// Frees the buffers of an array of columns and the array itself.
void BcpFreeColumns(BcpCol* cols, int ncols);

// Binds a column's buffer with bcp_bind.  On failure the driver diagnostics are on the hdbc.
bool BcpBindColumn(Connection* cnxn, BcpCol* c);

// Sets a column to NULL for the next row.  Like all the BcpPut functions it returns false either
// with a Python exception set or, for a driver failure, with the diagnostics left on the hdbc.
bool BcpPutNull(Connection* cnxn, BcpCol* c);

// Copies a fixed-width value (fixedSize bytes) into the column for the next row.
bool BcpPutFixed(Connection* cnxn, BcpCol* c, const void* value);

// Copies n bytes of variable-length data into the column, growing its buffer as needed.
bool BcpPutBytes(Connection* cnxn, BcpCol* c, const void* data, Py_ssize_t n);

// Widens 8-bit text to UTF-16LE in a SQLNCHAR column, taking each byte as the code point of the
// same value: exact for ASCII and for the data of a 1-byte (Latin-1) str.
bool BcpPutWidened(Connection* cnxn, BcpCol* c, const unsigned char* text, Py_ssize_t n);

// Writes a str as UTF-16LE into a SQLNCHAR column.
bool BcpPutWideStr(Connection* cnxn, BcpCol* c, PyObject* s);

// Writes the low `len` bytes of v to dst, least significant first.
void WriteLittleEndian(unsigned char* dst, unsigned long long v, int len);

#endif // BCPSESSION_H
