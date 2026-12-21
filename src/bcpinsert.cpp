#include "pyodbc.h"
#include "wrapper.h"
#include "textenc.h"
#include "connection.h"
#include "bcpsession.h"
#include "bcpinsert.h"

static int IsSpace(char c)
{
    return c==' ' || c=='\t' || c=='\r' || c=='\n' || c=='\f' || c=='\v';
}

static char Up(char c) { return (c>='a' && c<='z') ? (char)(c - 'a' + 'A') : c; }

static const char* SkipSpaceAndComments(const char* p)
{
    // Skips whitespace, line comments and block comments.  T-SQL block comments nest; an
    // inner comment ends this scan early, which leaves text the parser then rejects, so nesting can
    // only make the parser fall back, never accept something T-SQL reads differently.

    for (;;)
    {
        while (IsSpace(*p))
            ++p;
        if (p[0] == '-' && p[1] == '-')
        {
            p += 2;
            while (*p && *p != '\n' && *p != '\r')
                ++p;
            continue;
        }
        if (p[0] == '/' && p[1] == '*')
        {
            p += 2;
            while (*p && !(p[0] == '*' && p[1] == '/'))
                ++p;
            if (*p)
                p += 2;
            continue;
        }
        return p;
    }
}

static int MatchKeyword(const char** pp, const char* kw)
{
    // Case-insensitively matches a whole keyword at *pp, advancing past it on success.

    const char* p = *pp;
    for (const char* k = kw; *k; ++k, ++p)
        if (Up(*p) != *k)
            return 0;
    char c = *p;
    if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' ||
        c == '@' || c == '#' || c == '$' || (unsigned char)c >= 0x80)
        return 0;
    *pp = p;
    return 1;
}

static int ParseDelimitedIdentifier(const char** pp, char close, char* buf, int cap)
{
    // Parses an identifier delimited by `open`/`close`, where a doubled `close` is a literal one.

    const char* p = *pp + 1;
    int n = 0;
    while (*p)
    {
        if (*p == close)
        {
            if (p[1] != close)
            {
                *pp = p + 1;
                buf[n] = '\0';
                return n;
            }
            ++p;
        }
        if (n + 1 >= cap)
            return -1;
        buf[n++] = *p++;
    }
    return -1;
}

static int IsIdentifierStart(char c)
{
    return (c>='A' && c<='Z') || (c>='a' && c<='z') || c=='_' || c=='#' || c=='@';
}

static int IsIdentifierPart(char c)
{
    return IsIdentifierStart(c) || (c>='0' && c<='9') || c=='$';
}

// The T-SQL reserved keywords, sorted, which cannot be used as undelimited identifiers.
static const char* const RESERVED_WORDS[] = {
    "ADD", "ALL", "ALTER", "AND", "ANY", "AS", "ASC", "AUTHORIZATION", "BACKUP", "BEGIN",
    "BETWEEN", "BREAK", "BROWSE", "BULK", "BY", "CASCADE", "CASE", "CHECK", "CHECKPOINT",
    "CLOSE", "CLUSTERED", "COALESCE", "COLLATE", "COLUMN", "COMMIT", "COMPUTE", "CONSTRAINT",
    "CONTAINS", "CONTAINSTABLE", "CONTINUE", "CONVERT", "CREATE", "CROSS", "CURRENT",
    "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "CURRENT_USER", "CURSOR", "DATABASE",
    "DBCC", "DEALLOCATE", "DECLARE", "DEFAULT", "DELETE", "DENY", "DESC", "DISK", "DISTINCT",
    "DISTRIBUTED", "DOUBLE", "DROP", "DUMP", "ELSE", "END", "ERRLVL", "ESCAPE", "EXCEPT", "EXEC",
    "EXECUTE", "EXISTS", "EXIT", "EXTERNAL", "FETCH", "FILE", "FILLFACTOR", "FOR", "FOREIGN",
    "FREETEXT", "FREETEXTTABLE", "FROM", "FULL", "FUNCTION", "GOTO", "GRANT", "GROUP", "HAVING",
    "HOLDLOCK", "IDENTITY", "IDENTITYCOL", "IDENTITY_INSERT", "IF", "IN", "INDEX", "INNER",
    "INSERT", "INTERSECT", "INTO", "IS", "JOIN", "KEY", "KILL", "LEFT", "LIKE", "LINENO", "LOAD",
    "MERGE", "NATIONAL", "NOCHECK", "NONCLUSTERED", "NOT", "NULL", "NULLIF", "OF", "OFF",
    "OFFSETS", "ON", "OPEN", "OPENDATASOURCE", "OPENQUERY", "OPENROWSET", "OPENXML", "OPTION",
    "OR", "ORDER", "OUTER", "OVER", "PERCENT", "PIVOT", "PLAN", "PRECISION", "PRIMARY", "PRINT",
    "PROC", "PROCEDURE", "PUBLIC", "RAISERROR", "READ", "READTEXT", "RECONFIGURE", "REFERENCES",
    "REPLICATION", "RESTORE", "RESTRICT", "RETURN", "REVERT", "REVOKE", "RIGHT", "ROLLBACK",
    "ROWCOUNT", "ROWGUIDCOL", "RULE", "SAVE", "SCHEMA", "SECURITYAUDIT", "SELECT",
    "SEMANTICKEYPHRASETABLE", "SEMANTICSIMILARITYDETAILSTABLE", "SEMANTICSIMILARITYTABLE",
    "SESSION_USER", "SET", "SETUSER", "SHUTDOWN", "SOME", "STATISTICS", "SYSTEM_USER", "TABLE",
    "TABLESAMPLE", "TEXTSIZE", "THEN", "TO", "TOP", "TRAN", "TRANSACTION", "TRIGGER", "TRUNCATE",
    "TRY_CONVERT", "TSEQUAL", "UNION", "UNIQUE", "UNPIVOT", "UPDATE", "UPDATETEXT", "USE", "USER",
    "VALUES", "VARYING", "VIEW", "WAITFOR", "WHEN", "WHERE", "WHILE", "WITH", "WITHIN",
    "WRITETEXT",
};

static int CompareReserved(const void* key, const void* item)
{
    return strcmp((const char*)key, *(const char* const*)item);
}

static bool IsReservedWord(const char* ident)
{
    char upper[40];
    size_t n = strlen(ident);
    if (n >= sizeof(upper))
        return false;
    for (size_t i = 0; i <= n; ++i)
        upper[i] = Up(ident[i]);
    return bsearch(upper, RESERVED_WORDS, sizeof(RESERVED_WORDS) / sizeof(RESERVED_WORDS[0]),
                   sizeof(RESERVED_WORDS[0]), CompareReserved) != 0;
}

static int ParseIdentifier(const char** pp, char* buf, int cap)
{
    // Parses a regular or bracket-delimited identifier.  Regular identifiers are limited to ASCII
    // and may not be reserved words; quote-delimited ones are not accepted at all, since their
    // meaning depends on the connection's QUOTED_IDENTIFIER setting.  Statements using any of
    // these are left to the plain path.

    const char* p = *pp;
    if (*p == '[')
        return ParseDelimitedIdentifier(pp, ']', buf, cap);
    if (!IsIdentifierStart(*p))
        return -1;
    int n = 0;
    while (IsIdentifierPart(*p))
    {
        if (n + 1 >= cap)
            return -1;
        buf[n++] = *p++;
    }
    if ((unsigned char)*p >= 0x80)
        return -1;
    buf[n] = '\0';
    if (IsReservedWord(buf))
        return -1;
    *pp = p;
    return n;
}

static int ParseMarkers(const char** pp)
{
    // Parses `( ? [, ?]... )`, returning the number of markers or 0 if it is anything else.

    const char* p = SkipSpaceAndComments(*pp);
    if (*p != '(')
        return 0;
    ++p;
    int n = 0;
    for (;;)
    {
        p = SkipSpaceAndComments(p);
        if (*p != '?')
            return 0;
        ++p;
        ++n;
        p = SkipSpaceAndComments(p);
        if (*p == ',') { ++p; continue; }
        if (*p == ')') { ++p; break; }
        return 0;
    }
    *pp = p;
    return n;
}

static int AppendName(BcpInsert* ins, int* cap, const char* s)
{
    if (ins->nnames == *cap)
    {
        int ncap = *cap ? *cap * 2 : 8;
        char** np = (char**)PyMem_Realloc(ins->names, (size_t)ncap * sizeof(char*));
        if (!np)
            return 0;
        ins->names = np;
        *cap = ncap;
    }
    size_t len = strlen(s);
    char* copy = (char*)PyMem_Malloc(len + 1);
    if (!copy)
        return 0;
    memcpy(copy, s, len + 1);
    ins->names[ins->nnames++] = copy;
    return 1;
}

void BcpFreeInsert(BcpInsert* ins)
{
    for (int i = 0; i < ins->nnames; ++i)
        PyMem_Free(ins->names[i]);
    PyMem_Free(ins->names);
    ins->names = 0;
    ins->nnames = 0;
}

int BcpParseInsert(const char* sql, BcpInsert* out)
{
    memset(out, 0, sizeof(*out));

    const char* p = SkipSpaceAndComments(sql);
    if (!MatchKeyword(&p, "INSERT"))
        return 0;
    p = SkipSpaceAndComments(p);
    if (MatchKeyword(&p, "TOP"))
        return 0;
    if (MatchKeyword(&p, "INTO"))
        p = SkipSpaceAndComments(p);

    char parts[3][sizeof(out->table)];
    int nparts = 0;
    for (;;)
    {
        if (nparts == 3 || ParseIdentifier(&p, parts[nparts], (int)sizeof(parts[0])) <= 0)
            return 0;
        ++nparts;
        p = SkipSpaceAndComments(p);
        if (*p != '.')
            break;
        ++p;
        p = SkipSpaceAndComments(p);
        while (nparts < 3 && *p == '.')
        {
            parts[nparts++][0] = '\0';
            p = SkipSpaceAndComments(p + 1);
        }
    }
    strcpy(out->table, parts[nparts - 1]);
    if (nparts >= 2)
        strcpy(out->schema, parts[nparts - 2]);
    if (nparts == 3)
        strcpy(out->catalog, parts[0]);
    if (out->table[0] == '@')
        return 0;
    if (out->table[0] == '#' && !out->catalog[0])
        strcpy(out->catalog, "tempdb");

    int cap = 0;
    if (*p == '(')
    {
        ++p;
        for (;;)
        {
            p = SkipSpaceAndComments(p);
            char ident[sizeof(out->table)];
            if (ParseIdentifier(&p, ident, (int)sizeof(ident)) <= 0)
            {
                BcpFreeInsert(out);
                return 0;
            }
            if (!AppendName(out, &cap, ident))
            {
                BcpFreeInsert(out);
                PyErr_NoMemory();
                return -1;
            }
            p = SkipSpaceAndComments(p);
            if (*p == ',') { ++p; continue; }
            if (*p == ')') { ++p; break; }
            BcpFreeInsert(out);
            return 0;
        }
        p = SkipSpaceAndComments(p);
    }

    if (!MatchKeyword(&p, "VALUES") || (out->nmarkers = ParseMarkers(&p)) == 0)
    {
        BcpFreeInsert(out);
        return 0;
    }
    p = SkipSpaceAndComments(p);
    if (*p == ';')
        p = SkipSpaceAndComments(p + 1);
    if (*p != '\0')
    {
        BcpFreeInsert(out);
        return 0;
    }
    return 1;
}

static bool AppendQuoted(char* dst, size_t cap, const char* ident)
{
    // Appends `[ident]`, doubling any `]`, to a NUL-terminated buffer of capacity cap.

    size_t n = strlen(dst);
    if (n + 1 >= cap)
        return false;
    dst[n++] = '[';
    for (const char* s = ident; *s; ++s)
    {
        if (n + 3 >= cap)
            return false;
        dst[n++] = *s;
        if (*s == ']')
            dst[n++] = ']';
    }
    if (n + 2 > cap)
        return false;
    dst[n++] = ']';
    dst[n] = '\0';
    return true;
}

static bool QuotedTableNameUtf8(const BcpInsert& ins, char* buf, size_t cap)
{
    // Builds the quoted table name as UTF-8, e.g. "[db].[dbo].[t]" or "[tempdb]..[#t]".

    buf[0] = '\0';
    if (ins.catalog[0] && (!AppendQuoted(buf, cap, ins.catalog) || strlen(buf) + 2 > cap))
        return false;
    if (ins.catalog[0])
        strcat(buf, ".");
    if (ins.schema[0] && !AppendQuoted(buf, cap, ins.schema))
        return false;
    if ((ins.catalog[0] || ins.schema[0]) && strlen(buf) + 2 > cap)
        return false;
    if (ins.catalog[0] || ins.schema[0])
        strcat(buf, ".");
    return AppendQuoted(buf, cap, ins.table);
}

SQLWCHAR* BcpQuotedTableName(const BcpInsert& ins)
{
    char name[3 * (2 * sizeof(ins.table) + 3)];
    if (!QuotedTableNameUtf8(ins, name, sizeof(name)))
    {
        PyErr_SetString(PyExc_ValueError, "table name too long for BCP");
        return 0;
    }
    return BcpWideFromUtf8(name);
}

void BcpFreeTarget(BcpTarget* target)
{
    PyMem_Free(target->cols);
    target->cols = 0;
    target->ncols = 0;
}

static size_t WideLength(const SQLWCHAR* s)
{
    size_t n = 0;
    while (s[n])
        ++n;
    return n;
}

static int FetchTargetColumns(HDBC hdbc, SQLWCHAR* sql, SQLWCHAR* database, SQLWCHAR* name, BcpTarget* out)
{
    // Runs the catalog query on its own statement handle and collects the rows into *out.  A
    // column scale outside 0 to 38, which no SQL Server type has, leaves the table to the plain path,
    // since the formatters size their buffers from it.
    //
    // Returns 1 for a user table with at least one visible column, 0 otherwise, -1 on allocation
    // failure (Python exception set).

    HSTMT hstmt = SQL_NULL_HANDLE;
    if (!SQL_SUCCEEDED(SQLAllocHandle(SQL_HANDLE_STMT, hdbc, &hstmt)))
        return 0;

    int result = 0;
    int cap = 0;
    SQLLEN cbDatabase = SQL_NTS, cbName = SQL_NTS;
    char type[4] = {0};
    BcpTargetColumn col;
    SQLINTEGER systemType = 0, maxLength = 0, scale = 0, identity = 0, computed = 0, defaultId = 0;
    SQLINTEGER hasTrigger = 0, ignoreCase = 0, codePage = 0;
    SQLLEN cbType = 0, cbColName = 0, cbSystemType = 0, cbMaxLength = 0, cbScale = 0, cbIdentity = 0,
           cbComputed = 0, cbDefault = 0, cbTrigger = 0, cbIgnoreCase = 0, cbCodePage = 0;
    SQLSMALLINT resultCols = 0;
    SQLRETURN rc;

    SQLULEN databaseChars = (SQLULEN)WideLength(database);
    SQLULEN nameChars = (SQLULEN)WideLength(name);
    if (!SQL_SUCCEEDED(SQLBindParameter(hstmt, 1, SQL_PARAM_INPUT, SQL_C_WCHAR, SQL_WVARCHAR,
                                        databaseChars ? databaseChars : 1, 0, database, 0, &cbDatabase)) ||
        !SQL_SUCCEEDED(SQLBindParameter(hstmt, 2, SQL_PARAM_INPUT, SQL_C_WCHAR, SQL_WVARCHAR,
                                        nameChars ? nameChars : 1, 0, name, 0, &cbName)))
        goto done;
    Py_BEGIN_ALLOW_THREADS
    rc = SQLExecDirectW(hstmt, sql, SQL_NTS);
    Py_END_ALLOW_THREADS
    while (SQL_SUCCEEDED(rc) && SQL_SUCCEEDED(SQLNumResultCols(hstmt, &resultCols)) && resultCols == 0)
    {
        Py_BEGIN_ALLOW_THREADS
        rc = SQLMoreResults(hstmt);
        Py_END_ALLOW_THREADS
    }
    if (!SQL_SUCCEEDED(rc))
        goto done;

    SQLBindCol(hstmt, 1, SQL_C_CHAR, type, sizeof(type), &cbType);
    SQLBindCol(hstmt, 2, SQL_C_WCHAR, col.name, sizeof(col.name), &cbColName);
    SQLBindCol(hstmt, 3, SQL_C_SLONG, &systemType, 0, &cbSystemType);
    SQLBindCol(hstmt, 4, SQL_C_SLONG, &maxLength, 0, &cbMaxLength);
    SQLBindCol(hstmt, 5, SQL_C_SLONG, &scale, 0, &cbScale);
    SQLBindCol(hstmt, 6, SQL_C_SLONG, &identity, 0, &cbIdentity);
    SQLBindCol(hstmt, 7, SQL_C_SLONG, &computed, 0, &cbComputed);
    SQLBindCol(hstmt, 8, SQL_C_SLONG, &defaultId, 0, &cbDefault);
    SQLBindCol(hstmt, 9, SQL_C_SLONG, &hasTrigger, 0, &cbTrigger);
    SQLBindCol(hstmt, 10, SQL_C_SLONG, &ignoreCase, 0, &cbIgnoreCase);
    SQLBindCol(hstmt, 11, SQL_C_SLONG, &codePage, 0, &cbCodePage);

    result = 1;
    for (;;)
    {
        Py_BEGIN_ALLOW_THREADS
        rc = SQLFetch(hstmt);
        Py_END_ALLOW_THREADS
        if (rc == SQL_NO_DATA)
            break;
        if (!SQL_SUCCEEDED(rc) || type[0] != 'U' || cbColName == SQL_NULL_DATA)
        {
            result = 0;
            break;
        }
        if (out->ncols == cap)
        {
            int ncap = cap ? cap * 2 : 16;
            BcpTargetColumn* np = (BcpTargetColumn*)PyMem_Realloc(out->cols, (size_t)ncap * sizeof(BcpTargetColumn));
            if (!np)
            {
                PyErr_NoMemory();
                result = -1;
                break;
            }
            out->cols = np;
            cap = ncap;
        }
        if (scale < 0 || scale > 38)
        {
            result = 0;
            break;
        }
        col.systemType = (int)systemType;
        col.maxLength = (int)maxLength;
        col.scale = (int)scale;
        col.codePage = cbCodePage == SQL_NULL_DATA ? 0 : (int)codePage;
        col.identity = identity != 0;
        col.computed = computed != 0;
        col.hasDefault = defaultId != 0;
        out->cols[out->ncols++] = col;
        out->hasInsertTrigger = hasTrigger != 0;
        out->caseInsensitive = cbIgnoreCase != SQL_NULL_DATA && ignoreCase != 0;
    }
    if (result == 1 && out->ncols == 0)
        result = 0;

done:
    SQLFreeHandle(SQL_HANDLE_STMT, hstmt);
    if (result != 1)
        BcpFreeTarget(out);
    return result;
}

int BcpLoadTarget(Connection* cnxn, const BcpInsert& ins, bool setSavepoint, BcpTarget* out)
{
    out->ncols = 0;
    out->cols = 0;
    out->hasInsertTrigger = false;
    out->caseInsensitive = false;

    char db[2 * sizeof(ins.catalog) + 4] = "";
    if (ins.catalog[0] && (!AppendQuoted(db, sizeof(db) - 1, ins.catalog)))
        return 0;
    if (ins.catalog[0])
        strcat(db, ".");

    char sql[4 * sizeof(db) + 900];
    snprintf(sql, sizeof(sql),
             "%sSELECT o.type, c.name, c.system_type_id, c.max_length, c.scale, c.is_identity, c.is_computed, "
             "c.default_object_id, "
             "CASE WHEN EXISTS (SELECT 1 FROM %ssys.triggers tr JOIN %ssys.trigger_events te ON te.object_id = tr.object_id "
             "WHERE tr.parent_id = o.object_id AND tr.is_disabled = 0 AND te.type = 1) THEN 1 ELSE 0 END, "
             "CONVERT(int, COLLATIONPROPERTY((SELECT d.collation_name FROM sys.databases d "
             "WHERE d.name = COALESCE(NULLIF(?, N''), DB_NAME())), 'ComparisonStyle')) & 1, "
             "CONVERT(int, COLLATIONPROPERTY(c.collation_name, 'CodePage')) "
             "FROM %ssys.objects o JOIN %ssys.columns c ON c.object_id = o.object_id "
             "WHERE o.object_id = OBJECT_ID(?) ORDER BY c.column_id",
             setSavepoint ? "SAVE TRANSACTION pyodbc_bcp; " : "", db, db, db, db);

    SQLWCHAR* wsql = BcpWideFromUtf8(sql);
    if (!wsql)
        return -1;
    SQLWCHAR* wdatabase = BcpWideFromUtf8(ins.catalog);
    if (!wdatabase)
    {
        PyMem_Free(wsql);
        return -1;
    }
    SQLWCHAR* wname = BcpQuotedTableName(ins);
    if (!wname)
    {
        PyMem_Free(wdatabase);
        PyMem_Free(wsql);
        if (PyErr_ExceptionMatches(PyExc_ValueError))
        {
            PyErr_Clear();
            return 0;
        }
        return -1;
    }
    int result = FetchTargetColumns(cnxn->hdbc, wsql, wdatabase, wname, out);
    PyMem_Free(wname);
    PyMem_Free(wdatabase);
    PyMem_Free(wsql);
    return result;
}
