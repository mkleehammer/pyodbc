#ifndef BCPINSERT_H
#define BCPINSERT_H

// The INSERT statements the fast executemany path can carry out with BCP, and the columns of the
// tables they load.

struct Connection;

struct BcpInsert
{
    // A parsed `INSERT [INTO] [[catalog.]schema.]table [(columns)] VALUES (?, ...)` statement.
    // Names are unquoted UTF-8; catalog and schema are empty when omitted.

    char catalog[520];
    char schema[520];
    char table[520];
    char** names;
    int nnames;
    int nmarkers;
};

struct BcpTargetColumn
{
    // One column of the destination table, from its catalog metadata.

    SQLWCHAR name[129];
    int systemType;
    int maxLength;
    int scale;

    int codePage;
    // That of the column's collation (65001 for a UTF-8 one), or 0 for a column without one.

    bool identity;
    bool computed;
    bool hasDefault;
};

struct BcpTarget
{
    // The columns of a destination user table, in table order.

    int ncols;
    BcpTargetColumn* cols;

    bool hasInsertTrigger;
    // True if the table has an enabled INSERT trigger.

    bool caseInsensitive;
    // True if the table's database compares identifiers ignoring case.
};

// Parses an INSERT statement the fast path can carry out with BCP.
//
// Only a single parameterized VALUES row of bare ? markers is accepted, optionally followed by a
// semicolon: anything else (TOP, hints, OUTPUT, SELECT/EXEC sources, DEFAULT VALUES, literals or
// expressions, several rows, further statements) means BCP would not do what the statement says.
//
// Returns 1 if parsed, 0 if the statement is not one BCP can carry out, or -1 on allocation
// failure (Python exception set).  On success free with BcpFreeInsert.
int BcpParseInsert(const char* sql, BcpInsert* out);

// Frees the column names of a parsed INSERT.
void BcpFreeInsert(BcpInsert* ins);

// Builds the bracket-quoted name of the INSERT's table, e.g. "[db].[dbo].[t]", returning a string
// to free with PyMem_Free, or null with a Python exception set.
SQLWCHAR* BcpQuotedTableName(const BcpInsert& ins);

// Loads the destination columns of a parsed INSERT from the catalog views.
//
// Temporary tables are looked up in tempdb and three-part names in their own database.  With
// `setSavepoint`, the same round trip also sets the savepoint `pyodbc_bcp` in the caller's
// transaction, for the fast path to roll back to if a load fails in manual-commit mode; an unused
// savepoint is harmless, so this costs nothing when the load falls back.
//
// Returns 1 if the target is a user table whose columns are visible, 0 otherwise, or -1 on
// allocation failure (Python exception set).  On success free with BcpFreeTarget.
int BcpLoadTarget(Connection* cnxn, const BcpInsert& ins, bool setSavepoint, BcpTarget* out);

// Frees the columns of a loaded target.
void BcpFreeTarget(BcpTarget* target);

#endif // BCPINSERT_H
