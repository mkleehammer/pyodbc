#ifndef DBSPECIFIC_H
#define DBSPECIFIC_H

// Items specific to databases.
//
// Obviously we'd like to minimize this, but if they are needed this file isolates them.  I'd like for there to be a
// single build of pyodbc on each platform and not have a bunch of defines for supporting different databases.

// ---------------------------------------------------------------------------------------------------------------------
// SQL Server

#define SQL_SS_VARIANT -150     // SQL Server 2008 SQL_VARIANT type
#define SQL_SS_XML -152         // SQL Server 2005 XML type
#define SQL_DB2_DECFLOAT -360   // IBM DB/2 DECFLOAT type
#define SQL_DB2_XML -370        // IBM DB/2 XML type
#define SQL_SS_TIME2 -154       // SQL Server 2008 time type
#define SQL_DB2_BLOB -98        // IBM DB/2 BLOB type

// A pyodbc pseudo-type for setinputsizes that binds a timestamp parameter as SQL Server's
// datetime.  The Microsoft driver sends every SQL_TYPE_TIMESTAMP parameter as datetime2,
// whatever its size and scale, unless the parameter's IPD record sets SQL_CA_SS_SERVER_TYPE.
// The pseudo-type is never passed to the driver: binding replaces it with SQL_TYPE_TIMESTAMP
// and datetime's size and scale, then sets that field.  The value is outside the ranges
// ODBC and the SQL Server driver use for types.
#define SQL_SS_DATETIME -9150

#define SQL_CA_SS_SERVER_TYPE 1235  // SQL_CA_SS_BASE+35 in msodbcsql.h
#define SQL_SS_TYPE_DATETIME  2

// SQL Server bulk copy (BCP).  These match msodbcsql.h and sqlncli.h.

#define SQL_COPT_SS_BCP 1219    // The connection attribute that enables BCP
#define SQL_BCP_ON 1L

#define DB_IN 1                 // The bcp_init direction: into the table
#define SUCCEED 1
#define FAIL 0
#define SQL_VARLEN_DATA (-10)   // The bcp_bind length of data with a length prefix

#define SQLBIT 0x32             // Host types for bcp_bind
#define SQLINT2 0x34
#define SQLINT4 0x38
#define SQLINT8 0x7F
#define SQLFLT4 0x3B
#define SQLFLT8 0x3E
#define SQLBINARY 0x2D
#define SQLUNIQUEID 0x24
#define SQLCHARACTER 0x2F
#define SQLNCHAR 0xEF

#define BCPMAXERRS 1            // Options for bcp_control
#define BCPKEEPNULLS 5
#define BCPHINTS 10             // A char* hint list
#define BCPHINTSW 11            // A SQLWCHAR* hint list

struct SQL_SS_TIME2_STRUCT
{
   SQLUSMALLINT hour;
   SQLUSMALLINT minute;
   SQLUSMALLINT second;
   SQLUINTEGER  fraction;
};

// The SQLGUID type isn't always available when compiling, so we'll make our own with a
// different name.

struct PYSQLGUID
{
    // I was hoping to use uint32_t, etc., but they aren't included in a Python build.  I'm not
    // going to require that the compilers supply anything beyond that.  There is PY_UINT32_T,
    // but there is no 16-bit version.  We'll stick with Microsoft's WORD and DWORD which I
    // believe the ODBC headers will have to supply.
    DWORD Data1;
    WORD Data2;
    WORD Data3;
    byte Data4[8];
};

#endif // DBSPECIFIC_H
