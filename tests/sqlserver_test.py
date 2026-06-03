# ignore naive dates/datetimes (DTZnnn):
# ruff: noqa: DTZ001, DTZ005, DTZ011

import ctypes
import decimal
import gc
import os
import random
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from datetime import date, time, datetime
from functools import lru_cache

import pyodbc
import pytest


# WARNING: Wow Microsoft always manages to do the stupidest thing possible always trying to be
# smarter than everyone.  I worked with their APIs for since before "OLE" and it has always
# been a nanny state.  They won't read the UID and PWD from odbc.ini because it isn't secure.
# Really?  Less secure than what?  The next hack someone is going to use.  Do the straight
# forward thing and explain how to secure it.  it isn't their business how I deploy and secure.
#
# For every other DB we use a single default DSN but you can pass your own via an environment
# variable.  For SS, we can't just use a default DSN unless you want to go trusted.  (Which is
# more secure?  No.)   It'll be put into .bashrc most likely.  Way to go.  Now I'll go rename
# all of the others to DB specific names instead of PYODBC_CNXNSTR.  Hot garbage as usual.

CNXNSTR = os.environ.get('PYODBC_SQLSERVER', 'DSN=pyodbc-sqlserver')


def connect(autocommit=False, attrs_before=None):
    return pyodbc.connect(CNXNSTR, autocommit=autocommit, attrs_before=attrs_before)


DRIVER = connect().getinfo(pyodbc.SQL_DRIVER_NAME)
DRIVER_VERSION = tuple(int(n) for n in connect().getinfo(pyodbc.SQL_DRIVER_VER).split("."))
IS_FREETDS   = bool(re.search(r'(tsodbc|tdsodbc)', DRIVER, flags=re.IGNORECASE))
IS_MSODBCSQL = bool(re.search(r'(msodbcsql|sqlncli|sqlsrv32\.dll)', DRIVER, re.IGNORECASE))
IS_BCP_DRIVER = 'msodbcsql' in DRIVER.lower() and DRIVER_VERSION[0] >= 13


def _get_sqlserver_year():
    """
    Returns the release year of the current version of SQL Server, used to skip tests for
    features that are not supported.  If the current DB is not SQL Server, 0 is returned.
    """
    # We used to use the major version, but most documentation on the web refers to the year
    # (e.g. SQL Server 2019) so we'll use that for skipping tests that do not apply.
    if not IS_MSODBCSQL:
        return 0
    cnxn = connect()
    cursor = cnxn.cursor()
    row = cursor.execute("exec master..xp_msver 'ProductVersion'").fetchone()
    major = row.Character_Value.split('.', 1)[0]
    return {
        # https://sqlserverbuilds.blogspot.com/
        '8': 2000, '9': 2005, '10': 2008, '11': 2012, '12': 2014,
        '13': 2016, '14': 2017, '15': 2019, '16': 2022, '17': 2025
    }[major]


SQLSERVER_YEAR = _get_sqlserver_year()


@pytest.fixture
def cursor() -> Iterator[pyodbc.Cursor]:
    cnxn = connect()
    cur = cnxn.cursor()

    cur.execute("drop table if exists t1")
    cur.execute("drop table if exists t2")
    cur.execute("drop table if exists t3")
    cnxn.commit()

    yield cur

    if not cnxn.closed:
        cur.close()
        cnxn.close()


# The bulk copy (BCP) API needs a connection opened with SQL_COPT_SS_BCP.  The connection pool
# matches on the connection string, so BCP connections get their own APP name; otherwise a
# pooled connection opened without the attribute could be handed back.
BCP_CNXNSTR = CNXNSTR + ';APP=pyodbc-bcp-tests'


def bcp_connect(autocommit=True):
    return pyodbc.connect(BCP_CNXNSTR, autocommit=autocommit,
                          attrs_before={pyodbc.SQL_COPT_SS_BCP: pyodbc.SQL_BCP_ON})


@pytest.fixture
def bcp_cursor() -> Iterator[pyodbc.Cursor]:
    cnxn = bcp_connect()
    cur = cnxn.cursor()

    cur.execute("set lock_timeout 30000")
    cur.execute("drop table if exists t1")
    cur.execute("drop table if exists t2")

    yield cur

    if not cnxn.closed:
        cur.close()
        cnxn.close()


def test_text(cursor: pyodbc.Cursor):
    _test_vartype(cursor, 'text')


def test_varchar(cursor: pyodbc.Cursor):
    _test_vartype(cursor, 'varchar')


def test_nvarchar(cursor: pyodbc.Cursor):
    _test_vartype(cursor, 'nvarchar')


def test_varbinary(cursor: pyodbc.Cursor):
    _test_vartype(cursor, 'varbinary')


@pytest.mark.skipif(SQLSERVER_YEAR < 2005, reason='(max) not supported until 2005')
def test_unicode_longmax(cursor: pyodbc.Cursor):
    # Issue 188:	Segfault when fetching NVARCHAR(MAX) data over 511 bytes
    cursor.execute("select cast(replicate(N'x', 512) as nvarchar(max))")


def test_char(cursor: pyodbc.Cursor):
    value = "testing"
    cursor.execute("create table t1(s char(7))")
    cursor.execute("insert into t1 values(?)", "testing")
    v = cursor.execute("select * from t1").fetchone()[0]
    assert v == value


def test_int(cursor: pyodbc.Cursor):
    _test_scalar(cursor, 'int', [None, -1, 0, 1, 12345678])


def test_bigint(cursor: pyodbc.Cursor):
    _test_scalar(cursor, 'bigint', [None, -1, 0, 1, 0x123456789, 0x7FFFFFFF, 0xFFFFFFFF,
                                    0x123456789])


def test_overflow_int(cursor: pyodbc.Cursor):
    # python allows integers of any size, bigger than an 8 byte int can contain
    value = 9999999999999999999999999999999999999
    cursor.execute("create table t1(d bigint)")
    with pytest.raises(OverflowError):
        cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select * from t1").fetchall()
    assert result == []


def test_float(cursor: pyodbc.Cursor):
    _test_scalar(cursor, 'float', [None, -200, -1, 0, 1, 1234.5, -200, .00012345])


def test_non_numeric_float(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(d float)")
    for value in (float('+Infinity'), float('-Infinity'), float('NaN')):
        with pytest.raises(pyodbc.ProgrammingError):
            cursor.execute("insert into t1 values (?)", value)
    if IS_FREETDS:
        # Give the driver a chance to unconfuse itself. Without creating and closing
        # this second connection, this test will pass, but the next test in the queue
        # depending on the cursor-generator fixture will fail when that fixture tries
        # to commit the "DROP TABLE IF EXISTS…" statements, triggering an exception.
        # For details refer to https://github.com/FreeTDS/freetds/issues/718.
        conn2 = connect()
        conn2.close()


def test_drivers():
    p = pyodbc.drivers()
    assert isinstance(p, list)


def test_datasources():
    p = pyodbc.dataSources()
    assert isinstance(p, dict)


def test_failed_connect_raises():
    # The error is read before any Connection object exists, which used to segfault.
    with pytest.raises(pyodbc.InterfaceError):
        pyodbc.connect('DSN=pyodbc-no-such-dsn')


def test_getinfo_string():
    cnxn = connect()
    value = cnxn.getinfo(pyodbc.SQL_CATALOG_NAME_SEPARATOR)
    assert isinstance(value, str)


def test_getinfo_bool():
    cnxn = connect()
    value = cnxn.getinfo(pyodbc.SQL_ACCESSIBLE_TABLES)
    assert isinstance(value, bool)


def test_getinfo_int():
    cnxn = connect()
    value = cnxn.getinfo(pyodbc.SQL_DEFAULT_TXN_ISOLATION)
    assert isinstance(value, int)


def test_getinfo_smallint():
    cnxn = connect()
    value = cnxn.getinfo(pyodbc.SQL_CONCAT_NULL_BEHAVIOR)
    assert isinstance(value, int)


def test_no_fetch(cursor: pyodbc.Cursor):
    # Issue 89 with FreeTDS: Multiple selects (or catalog functions that issue selects) without
    # fetches seem to confuse the driver.
    cursor.execute('select 1')
    cursor.execute('select 1')
    cursor.execute('select 1')


def test_decode_meta(cursor: pyodbc.Cursor):
    """
    Ensure column names with non-ASCII characters are converted using the configured encodings.
    """
    # This is from GitHub issue #190
    cursor.execute("create table t1(a int)")
    cursor.execute("insert into t1 values (1)")
    cursor.execute('select a as "Tipología" from t1')
    assert cursor.description[0][0] == "Tipología"


def test_exc_integrity(cursor: pyodbc.Cursor):
    "Make sure an IntegretyError is raised"
    # This is really making sure we are properly encoding and comparing the SQLSTATEs.
    cursor.execute("create table t1(s1 varchar(10) primary key)")
    cursor.execute("insert into t1 values ('one')")
    with pytest.raises(pyodbc.IntegrityError):
        cursor.execute("insert into t1 values ('one')")


def test_multiple_bindings(cursor: pyodbc.Cursor):
    "More than one bind and select on a cursor"
    cursor.execute("create table t1(n int)")
    cursor.execute("insert into t1 values (?)", 1)
    cursor.execute("insert into t1 values (?)", 2)
    cursor.execute("insert into t1 values (?)", 3)
    for _ in range(3):
        cursor.execute("select n from t1 where n < ?", 10)
        cursor.execute("select n from t1 where n < 3")


def test_different_bindings(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(n int)")
    cursor.execute("create table t2(d datetime)")
    cursor.execute("insert into t1 values (?)", 1)
    cursor.execute("insert into t2 values (?)", datetime.now())


SMALL_FENCEPOST_SIZES = [None, 0, 1, 255, 256, 510, 511, 512, 1023, 1024, 2047, 2048, 4000]
LARGE_FENCEPOST_SIZES = SMALL_FENCEPOST_SIZES + [4095, 4096, 4097, 10 * 1024, 20 * 1024]


def _test_vartype(cursor: pyodbc.Cursor, datatype):

    is_binary = datatype in {"blob", "varbinary"}
    encoding = "utf8" if is_binary else None

    if datatype == 'text':
        lengths = LARGE_FENCEPOST_SIZES
    else:
        lengths = SMALL_FENCEPOST_SIZES

    assert cursor.connection.readvar_initsize == 4096
    for initsize in (None, 1024 * 1024, 0):
        if initsize is not None:
            cursor.connection.readvar_initsize = initsize

        if datatype == 'text':
            cursor.execute(f"create table t1(c1 {datatype})")
        else:
            maxlen = lengths[-1]
            cursor.execute(f"create table t1(c1 {datatype}({maxlen}))")

        for length in lengths:

            # FreeTDS did not support SQLDescribeParam until version 1.5.16 (see ticket
            # https://github.com/FreeTDS/freetds/issues/104), so pyodbc had to infer the
            # SQL type from the Python value. None carries no type information, causing
            # pyodbc to fall back to SQL_VARCHAR, which SQL Server rejects for binary
            # columns.
            if length is None and IS_FREETDS and is_binary and DRIVER_VERSION < (1, 5, 16):
                continue

            cursor.execute("delete from t1")

            value = _generate_str(length, encoding=encoding)

            try:
                cursor.execute("insert into t1 values(?)", value)
            except pyodbc.Error as ex:
                if value is None:
                    msg = f"{datatype} insert of NULL failed"
                else:
                    msg = f'{datatype} insert failed: length={length} len={len(value)}'
                raise Exception(msg) from ex

            v = cursor.execute("select * from t1").fetchone()[0]
            assert v == value

        cursor.execute("drop table t1")


def _test_scalar(cursor: pyodbc.Cursor, datatype, values):
    """
    A simple test wrapper for types that are identical when written and read.
    """
    cursor.execute(f"create table t1(c1 {datatype})")
    for value in values:
        cursor.execute("delete from t1")
        cursor.execute("insert into t1 values (?)", value)
        v = cursor.execute("select c1 from t1").fetchone()[0]
        assert v == value


def test_noscan(cursor: pyodbc.Cursor):
    assert cursor.noscan is False
    cursor.noscan = True
    assert cursor.noscan is True


def test_nonnative_uuid(cursor: pyodbc.Cursor):
    # Resetting the native_uuid flag should force return of a text value.
    # Note that SQL Server seems to always return uppercase.
    value = uuid.uuid4()
    cursor.execute("create table t1(n uniqueidentifier)")
    cursor.execute("insert into t1 values (?)", value)

    saved_native_uuid = pyodbc.native_uuid
    try:
        pyodbc.native_uuid = False
        result = cursor.execute("select n from t1").fetchval()
    finally:
        pyodbc.native_uuid = saved_native_uuid
    assert isinstance(result, str)
    assert result == str(value).upper()


def test_native_uuid(cursor: pyodbc.Cursor):
    # With the native_uuid flag set we should get a uuid.UUID object.
    value = uuid.uuid4()
    cursor.execute("create table t1(n uniqueidentifier)")
    cursor.execute("insert into t1 values (?)", value)

    saved_native_uuid = pyodbc.native_uuid
    try:
        pyodbc.native_uuid = True
        result = cursor.execute("select n from t1").fetchval()
    finally:
        pyodbc.native_uuid = saved_native_uuid
    assert isinstance(result, uuid.UUID)
    assert value == result


def test_nextset(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(i int)")
    for i in range(4):
        cursor.execute("insert into t1(i) values(?)", i)

    cursor.execute(
        """
        select i from t1 where i < 2 order by i;
        select i from t1 where i >= 2 order by i
        """)

    for i, row in enumerate(cursor):
        assert i == row.i

    assert cursor.nextset()

    for i, row in enumerate(cursor):
        assert i + 2 == row.i


@pytest.mark.skipif(IS_FREETDS, reason='https://github.com/FreeTDS/freetds/issues/230')
def test_nextset_with_raiserror(cursor: pyodbc.Cursor):
    cursor.execute("select i = 1; RAISERROR('c', 16, 1);")
    row = next(cursor)
    assert row.i == 1
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.nextset()


def test_fixed_unicode(cursor: pyodbc.Cursor):
    value = "t\xebsting"
    cursor.execute("create table t1(s nchar(7))")
    cursor.execute("insert into t1 values(?)", "t\xebsting")
    v = cursor.execute("select * from t1").fetchone()[0]
    assert isinstance(v, str)
    assert len(v) == len(value)
    # If we alloc'd wrong, the test below might work because of an embedded NULL
    assert v == value


def test_chinese(cursor: pyodbc.Cursor):
    v = '我的'
    cursor.execute("SELECT N'我的' AS [Name]")
    row = cursor.fetchone()
    assert row[0] == v

    cursor.execute("SELECT N'我的' AS [Name]")
    rows = cursor.fetchall()
    assert rows[0][0] == v


def test_bit(cursor: pyodbc.Cursor):
    value = True
    cursor.execute("create table t1(b bit)")
    cursor.execute("insert into t1 values (?)", value)
    v = cursor.execute("select b from t1").fetchone()[0]
    assert isinstance(v, bool)
    assert v == value


def test_decimal(cursor: pyodbc.Cursor):
    # From test provided by planders (thanks!) in Issue 91

    for mode in ('binary', 'text', 'locale'):
        for (precision, scale, negative) in [
                (1, 0, False), (1, 0, True), (6, 0, False), (6, 2, False),
                (6, 4, True), (6, 6, True), (38, 0, False), (38, 10, False),
                (38, 38, False), (38, 0, True), (38, 10, True), (38, 38, True)]:

            cursor.connection.decimal_mode = mode
            try:
                cursor.execute("drop table t1")
            except Exception:
                pass

            cursor.execute(f"create table t1(d decimal({precision}, {scale}))")

            # Construct a decimal that uses the maximum precision and scale.
            sign   = negative and '-' or ''
            before = '9' * (precision - scale)
            after  = scale and ('.' + '9' * scale) or ''
            decStr = f'{sign}{before}{after}'
            value = Decimal(decStr)

            cursor.execute("insert into t1 values(?)", value)

            v = cursor.execute("select d from t1").fetchval()
            assert v == value


def test_decimal_e(cursor: pyodbc.Cursor):
    """Ensure exponential notation decimals are properly handled"""
    value = Decimal((0, (1, 2, 3), 5))  # prints as 1.23E+7
    cursor.execute("create table t1(d decimal(10, 2))")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select * from t1").fetchone()[0]
    assert result == value


def test_decimal_fast_executemany_huge_exponent(cursor: pyodbc.Cursor):
    """An exponent far too large for SQL_NUMERIC_STRUCT is an overflow, not a crash."""
    cursor.execute("create table t1(v decimal(18, 2))")
    cursor.fast_executemany = True
    # The largest exponent decimal allows, which is smaller on 32-bit platforms.
    value = Decimal(f"1E+{decimal.MAX_EMAX}")
    with pytest.raises(pyodbc.ProgrammingError, match="Numeric overflow"):
        cursor.executemany("insert into t1 values (?)", [(value,)])


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_decimal_special_values_rejected(cursor: pyodbc.Cursor, value):
    # pyodbc sends NaN and Infinity as text, for databases that store them, and SQL Server
    # rejects them.
    cursor.execute("create table t1(v decimal(18, 2))")
    with pytest.raises(pyodbc.DataError):
        cursor.execute("insert into t1 values (?)", Decimal(value))
    assert cursor.execute("select count(*) from t1").fetchval() == 0


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_decimal_special_values_fast_executemany_rejected(cursor: pyodbc.Cursor, value):
    # A SQL_NUMERIC_STRUCT cannot hold these.
    cursor.execute("create table t1(v decimal(18, 2))")
    cursor.fast_executemany = True
    with pytest.raises(pyodbc.ProgrammingError, match="fast_executemany"):
        cursor.executemany("insert into t1 values (?)", [(Decimal(value),)])


@pytest.mark.parametrize("fast", [False, True])
def test_decimal_snan_rejected(cursor: pyodbc.Cursor, fast):
    cursor.execute("create table t1(v decimal(18, 2))")
    cursor.fast_executemany = fast
    with pytest.raises(pyodbc.ProgrammingError, match="signaling NaN"):
        cursor.executemany("insert into t1 values (?)", [(Decimal("sNaN"),)])


def test_fast_executemany_cursor_usable_after_dae_error(cursor: pyodbc.Cursor):
    """
    An error while sending data-at-execution (max-type) parameters must restore the
    cursor's parameter-array settings, or the next execute on the cursor fails or crashes.
    """
    cursor.execute("create table t1(id int primary key, v varchar(max))")
    cursor.execute("insert into t1 values (1, 'x')")
    cursor.fast_executemany = True
    with pytest.raises(pyodbc.IntegrityError):
        cursor.executemany("insert into t1 values (?, ?)", [(i, "a") for i in range(1, 6)])

    cursor.execute("insert into t1(id, v) values (?, ?)", 100, "z")
    assert cursor.execute("select v from t1 where id = 100").fetchval() == "z"


@pytest.mark.parametrize("prec", [10, 28, 38])
def test_decimal_fast_executemany_ignores_context_precision(cursor: pyodbc.Cursor, prec):
    """
    fast_executemany must not round Decimal parameters to the calling thread's decimal
    context precision (28 digits by default).
    https://github.com/mkleehammer/pyodbc/issues/1507
    """
    cursor.execute("create table t1(v decimal(38, 10), w decimal(38, 0))")
    cursor.fast_executemany = True

    # 38 significant digits, more than the default context precision of 28.
    value = Decimal("1234567890123456789012345678.1234567891")
    # Rounds up to 1E+38 under a 28-digit context, which does not fit decimal(38, 0).
    max_int = Decimal("9" * 38)

    with decimal.localcontext() as ctx:
        ctx.prec = prec
        cursor.executemany("insert into t1(v, w) values (?, ?)", [(value, max_int)])

    row = cursor.execute("select v, w from t1").fetchone()
    assert row.v == value
    assert row.w == max_int


def test_decimal_fast_executemany_trailing_zeros(cursor: pyodbc.Cursor):
    """Trailing zeros, zeros with any exponent, and negative values still bind correctly."""
    cursor.execute("create table t1(id int, v decimal(20, 4))")
    cursor.fast_executemany = True

    values = [
        Decimal("1.50"), Decimal("100"), Decimal("0"), Decimal("0.00"),
        Decimal("0E-10"), Decimal("-12.3400"), Decimal((0, (1, 2, 3), 5)),
    ]
    cursor.executemany("insert into t1(id, v) values (?, ?)", list(enumerate(values)))

    rows = cursor.execute("select id, v from t1 order by id").fetchall()
    assert [r.v for r in rows] == values


@pytest.mark.parametrize("fast", [False, True])
def test_setinputsizes_without_scale(cursor: pyodbc.Cursor, fast):
    """
    A (sqltype, size) input size with no scale must keep the existing scale, not use the
    size as the scale.  Scale 18 with precision 18 made both values out of range.
    """
    cursor.execute("create table t1(id int, v decimal(18, 2))")
    cursor.fast_executemany = fast
    cursor.setinputsizes([None, (pyodbc.SQL_DECIMAL, 18)])
    cursor.executemany("insert into t1(id, v) values (?, ?)", [(0, 123), (1, Decimal("4.5"))])

    rows = cursor.execute("select v from t1 order by id").fetchall()
    assert [r.v for r in rows] == [Decimal("123.00"), Decimal("4.50")]


def test_subquery_params(cursor: pyodbc.Cursor):
    """Ensure parameter markers work in a subquery"""
    cursor.execute("create table t1(id integer, s varchar(20))")
    cursor.execute("insert into t1 values (?,?)", 1, 'test')
    row = cursor.execute("""
                              select x.id
                              from (
                                select id
                                from t1
                                where s = ?
                                  and id between ? and ?
                               ) x
                               """, 'test', 1, 10).fetchone()
    assert row is not None
    assert row[0] == 1


def test_close_cnxn():
    """Make sure using a Cursor after closing its connection doesn't crash."""

    cnxn = connect()
    cursor = cnxn.cursor()

    cursor.execute("drop table if exists t1")
    cursor.execute("create table t1(id integer, s varchar(20))")
    cursor.execute("insert into t1 values (?,?)", 1, 'test')
    cursor.execute("select * from t1")

    cnxn.close()

    # Now that the connection is closed, we expect an exception.  (If the code attempts to use
    # the HSTMT, we'll get an access violation instead.)
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.execute("select * from t1")


def test_empty_string(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(s varchar(20))")
    cursor.execute("insert into t1 values(?)", "")


def test_empty_string_encoding():
    cnxn = connect()
    cnxn.setdecoding(pyodbc.SQL_CHAR, encoding='shift_jis')
    value = ""
    cursor = cnxn.cursor()
    cursor.execute("create table t1(s varchar(20))")
    cursor.execute("insert into t1 values(?)", value)
    v = cursor.execute("select * from t1").fetchone()[0]
    assert v == value


def test_fixed_str(cursor: pyodbc.Cursor):
    value = "testing"
    cursor.execute("create table t1(s char(7))")
    cursor.execute("insert into t1 values(?)", value)
    v = cursor.execute("select * from t1").fetchone()[0]
    assert isinstance(v, str)
    assert len(v) == len(value)
    # If we alloc'd wrong, the test below might work because of an embedded NULL
    assert v == value


def test_empty_unicode(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(s nvarchar(20))")
    cursor.execute("insert into t1 values(?)", "")


def test_empty_unicode_encoding():
    cnxn = connect()
    cnxn.setdecoding(pyodbc.SQL_CHAR, encoding='shift_jis')
    value = ""
    cursor = cnxn.cursor()
    cursor.execute("create table t1(s nvarchar(20))")
    cursor.execute("insert into t1 values(?)", value)
    v = cursor.execute("select * from t1").fetchone()[0]
    assert v == value


def test_negative_row_index(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(s varchar(20))")
    cursor.execute("insert into t1 values(?)", "1")
    row = cursor.execute("select * from t1").fetchone()
    assert row[0] == "1"
    assert row[-1] == "1"


def test_version():
    assert len(pyodbc.version.split('.')) == 3  # 1.3.1 etc.


@pytest.mark.skipif(IS_MSODBCSQL and SQLSERVER_YEAR < 2008,
                    reason='Date not supported until 2008?')
def test_date(cursor: pyodbc.Cursor):
    value = date.today()

    cursor.execute("create table t1(d date)")
    cursor.execute("insert into t1 values (?)", value)

    result = cursor.execute("select d from t1").fetchone()[0]
    assert isinstance(result, date)
    assert value == result


@pytest.mark.skipif(IS_MSODBCSQL and SQLSERVER_YEAR < 2008,
                    reason='Time not supported until 2008?')
def test_time(cursor: pyodbc.Cursor):
    value = datetime.now().time()

    # We aren't yet writing values using the new extended time type so the value written to the
    # database is only down to the second.
    value = value.replace(microsecond=0)

    cursor.execute("create table t1(t time)")
    cursor.execute("insert into t1 values (?)", value)

    result = cursor.execute("select t from t1").fetchone()[0]
    assert isinstance(result, time)
    assert value == result


def test_datetime(cursor: pyodbc.Cursor):
    value = datetime(2007, 1, 15, 3, 4, 5)

    cursor.execute("create table t1(dt datetime)")
    cursor.execute("insert into t1 values (?)", value)

    result = cursor.execute("select dt from t1").fetchone()[0]
    assert isinstance(result, datetime)
    assert value == result


def test_datetime_fraction(cursor: pyodbc.Cursor):
    # SQL Server supports milliseconds, but Python's datetime supports nanoseconds, so the most
    # granular datetime supported is xxx000.

    value = datetime(2007, 1, 15, 3, 4, 5, 123000)

    cursor.execute("create table t1(dt datetime)")
    cursor.execute("insert into t1 values (?)", value)

    result = cursor.execute("select dt from t1").fetchone()[0]
    assert isinstance(result, datetime)
    assert value == result


def test_datetime_fraction_rounded(cursor: pyodbc.Cursor):
    # SQL Server supports milliseconds, but Python's datetime supports nanoseconds.  pyodbc
    # rounds down to what the database supports.

    full    = datetime(2007, 1, 15, 3, 4, 5, 123456)
    rounded = datetime(2007, 1, 15, 3, 4, 5, 123000)

    cursor.execute("create table t1(dt datetime)")
    cursor.execute("insert into t1 values (?)", full)

    result = cursor.execute("select dt from t1").fetchone()[0]
    assert isinstance(result, datetime)
    assert rounded == result


def test_datetime2(cursor: pyodbc.Cursor):
    value = datetime(2007, 1, 15, 3, 4, 5)

    cursor.execute("create table t1(dt datetime2)")
    cursor.execute("insert into t1 values (?)", value)

    result = cursor.execute("select dt from t1").fetchone()[0]
    assert isinstance(result, datetime)
    assert value == result


@pytest.mark.parametrize("fast", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(IS_FREETDS and DRIVER_VERSION < (1, 5, 15),
                                                reason="FreeTDS ignores bind offset")),
])
def test_datetime_inputsizes_scale(cursor: pyodbc.Cursor, fast):
    "A timestamp scale from setinputsizes truncates the fraction to that many digits"
    cursor.execute("create table t1(id int, dt datetime2)")
    cursor.fast_executemany = fast
    cursor.setinputsizes([None, (pyodbc.SQL_TYPE_TIMESTAMP, 23, 3)])
    cursor.executemany("insert into t1 values (?, ?)",
                       [(1, datetime(2007, 1, 15, 3, 4, 5, 123456))])

    result = cursor.execute("select dt from t1").fetchval()
    assert result == datetime(2007, 1, 15, 3, 4, 5, 123000)


@pytest.mark.skipif(not IS_MSODBCSQL, reason="SQL_CA_SS_SERVER_TYPE is a Microsoft field")
@pytest.mark.parametrize("fast", [False, True])
def test_ss_datetime(cursor: pyodbc.Cursor, fast):
    "SQL_SS_DATETIME sends a timestamp as SQL Server's datetime instead of datetime2"
    cursor.execute("create table t1(id int, v sql_variant)")
    cursor.fast_executemany = fast
    cursor.setinputsizes([None, (pyodbc.SQL_SS_DATETIME,)])
    cursor.executemany("insert into t1 values (?, ?)",
                       [(1, datetime(2007, 1, 15, 3, 4, 5, 123456)), (2, None)])

    rows = cursor.execute("""
        select id,
               cast(sql_variant_property(v, 'BaseType') as varchar(20)),
               cast(v as datetime)
        from t1 order by id
        """).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, 'datetime', datetime(2007, 1, 15, 3, 4, 5, 123000)),
        (2, None, None),
    ]


@pytest.mark.skipif(not IS_MSODBCSQL, reason="SQL_CA_SS_SERVER_TYPE is a Microsoft field")
def test_ss_datetime_not_kept(cursor: pyodbc.Cursor):
    "A statement bound with SQL_SS_DATETIME sends datetime2 once the input size is cleared"
    sql = """
        select cast(sql_variant_property(convert(sql_variant, ?), 'BaseType') as varchar(20))
        """
    value = datetime(2007, 1, 15, 3, 4, 5)
    cursor.setinputsizes([(pyodbc.SQL_SS_DATETIME,)])
    assert cursor.execute(sql, value).fetchval() == 'datetime'
    cursor.setinputsizes(None)
    assert cursor.execute(sql, value).fetchval() == 'datetime2'


def test_sp_results(cursor: pyodbc.Cursor):
    cursor.execute(
        """
        Create procedure proc1
        AS
          select top 10 name, id, xtype, refdate
          from sysobjects
        """)
    rows = cursor.execute("exec proc1").fetchall()
    assert isinstance(rows, list)
    assert len(rows) == 10  # there has to be at least 10 items in sysobjects
    assert isinstance(rows[0].refdate, datetime)


def test_sp_results_from_temp(cursor: pyodbc.Cursor):

    # Note: I've used "set nocount on" so that we don't get the number of rows deleted from
    # #tmptable.  If you don't do this, you'd need to call nextset() once to skip it.

    cursor.execute(
        """
        Create procedure proc1
        AS
          set nocount on
          select top 10 name, id, xtype, refdate
          into #tmptable
          from sysobjects

          select * from #tmptable
        """)
    cursor.execute("exec proc1")
    assert cursor.description is not None
    assert len(cursor.description) == 4

    rows = cursor.fetchall()
    assert isinstance(rows, list)
    assert len(rows) == 10      # there has to be at least 10 items in sysobjects
    assert isinstance(rows[0].refdate, datetime)


def test_sp_results_from_vartbl(cursor: pyodbc.Cursor):
    cursor.execute(
        """
        Create procedure proc1
        AS
          set nocount on
          declare @tmptbl table(name varchar(100), id int, xtype varchar(4), refdate datetime)

          insert into @tmptbl
          select top 10 name, id, xtype, refdate
          from sysobjects

          select * from @tmptbl
        """)
    cursor.execute("exec proc1")
    rows = cursor.fetchall()
    assert isinstance(rows, list)
    assert len(rows) == 10  # there has to be at least 10 items in sysobjects
    assert isinstance(rows[0].refdate, datetime)


def test_sp_with_dates(cursor: pyodbc.Cursor):
    # Reported in the forums that passing two datetimes to a stored procedure doesn't work.
    cursor.execute(
        """
        if exists (select * from dbo.sysobjects where id = object_id(N'[test_sp]')
             and OBJECTPROPERTY(id, N'IsProcedure') = 1)
          drop procedure [dbo].[test_sp]
        """)
    cursor.execute(
        """
        create procedure test_sp(@d1 datetime, @d2 datetime)
        AS
          declare @d as int
          set @d = datediff(year, @d1, @d2)
          select @d
        """)
    cursor.execute("exec test_sp ?, ?", datetime.now(), datetime.now())
    rows = cursor.fetchall()
    assert rows is not None
    assert rows[0][0] == 0   # 0 years apart


def test_sp_with_none(cursor: pyodbc.Cursor):
    # Reported in the forums that passing None caused an error.
    cursor.execute(
        """
        if exists (select * from dbo.sysobjects where id = object_id(N'[test_sp]')
             and OBJECTPROPERTY(id, N'IsProcedure') = 1)
          drop procedure [dbo].[test_sp]
        """)
    cursor.execute(
        """
        create procedure test_sp(@x varchar(20))
        AS
          declare @y varchar(20)
          set @y = @x
          select @y
        """)
    cursor.execute("exec test_sp ?", None)
    rows = cursor.fetchall()
    assert rows is not None
    assert rows[0][0] is None   # 0 years apart


#
# rowcount
#


def test_rowcount_delete(cursor: pyodbc.Cursor):
    # After DDL (DROP TABLE), rowcount is driver-defined per the ODBC spec.
    # Microsoft's driver might reliably return -1 here, but that's not true
    # for FreeTDS.
    if IS_MSODBCSQL:
        assert cursor.rowcount == -1
    cursor.execute("create table t1(i int)")
    count = 4
    for i in range(count):
        cursor.execute("insert into t1 values (?)", i)
    cursor.execute("delete from t1")
    assert cursor.rowcount == count


def test_rowcount_nodata(cursor: pyodbc.Cursor):
    """
    This represents a different code path than a delete that deleted something.

    The return value is SQL_NO_DATA and code after it was causing an error.  We could use
    SQL_NO_DATA to step over the code that errors out and drop down to the same SQLRowCount
    code.  On the other hand, we could hardcode a zero return value.
    """
    cursor.execute("create table t1(i int)")
    # This is a different code path internally.
    cursor.execute("delete from t1")
    assert cursor.rowcount == 0


def test_rowcount_select(cursor: pyodbc.Cursor):
    """
    Ensure Cursor.rowcount is set properly after a select statement.

    pyodbc calls SQLRowCount after each execute and sets Cursor.rowcount, but SQL Server 2005
    returns -1 after a select statement, so we'll test for that behavior.  This is valid
    behavior according to the DB API specification, but people don't seem to like it.
    """
    cursor.execute("create table t1(i int)")
    count = 4
    for i in range(count):
        cursor.execute("insert into t1 values (?)", i)
    cursor.execute("select * from t1")
    assert cursor.rowcount == -1

    rows = cursor.fetchall()
    assert len(rows) == count
    assert cursor.rowcount == -1


def test_rowcount_reset(cursor: pyodbc.Cursor):
    "Ensure rowcount is reset after DDL"
    cursor.execute("create table t1(i int)")
    count = 4
    for i in range(count):
        cursor.execute("insert into t1 values (?)", i)
    assert cursor.rowcount == 1

    cursor.execute("create table t2(i int)")
    ddl_rowcount = (0 if IS_FREETDS else -1)
    assert cursor.rowcount == ddl_rowcount


def test_retcursor_delete(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(i int)")
    cursor.execute("insert into t1 values (1)")
    v = cursor.execute("delete from t1")
    assert v == cursor


def test_retcursor_nodata(cursor: pyodbc.Cursor):
    """
    This represents a different code path than a delete that deleted something.

    The return value is SQL_NO_DATA and code after it was causing an error.  We could use
    SQL_NO_DATA to step over the code that errors out and drop down to the same SQLRowCount
    code.
    """
    cursor.execute("create table t1(i int)")
    # This is a different code path internally.
    v = cursor.execute("delete from t1")
    assert v == cursor


def test_retcursor_select(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(i int)")
    cursor.execute("insert into t1 values (1)")
    v = cursor.execute("select * from t1")
    assert v == cursor


def table_with_spaces(cursor: pyodbc.Cursor):
    "Ensure we can select using [x z] syntax"

    try:
        cursor.execute("create table [test one](int n)")
        cursor.execute("insert into [test one] values(1)")
        cursor.execute("select * from [test one]")
        v = cursor.fetchone()[0]
        assert v == 1
    finally:
        cursor.rollback()


def test_lower_case():
    "Ensure pyodbc.lowercase forces returned column names to lowercase."
    try:
        pyodbc.lowercase = True
        cnxn = connect()
        cursor = cnxn.cursor()

        cursor.execute("create table t1(Abc int, dEf int)")
        cursor.execute("select * from t1")

        names = [t[0] for t in cursor.description]
        names.sort()

        assert names == ["abc", "def"]
    finally:
        # Put it back so other tests don't fail.
        pyodbc.lowercase = False


def test_row_description(cursor: pyodbc.Cursor):
    """
    Ensure Cursor.description is accessible as Row.cursor_description.
    """
    cursor.execute("create table t1(a int, b char(3))")
    cursor.execute("insert into t1 values(1, 'abc')")
    row = cursor.execute("select * from t1").fetchone()
    assert cursor.description == row.cursor_description


def test_temp_select(cursor: pyodbc.Cursor):
    # A project was failing to create temporary tables via select into.
    cursor.execute("create table t1(s char(7))")
    cursor.execute("insert into t1 values(?)", "testing")
    v = cursor.execute("select * from t1").fetchone()[0]
    assert isinstance(v, str)
    assert v == "testing"

    cursor.execute("select s into t2 from t1")
    v = cursor.execute("select * from t1").fetchone()[0]
    assert isinstance(v, str)
    assert v == "testing"


def test_executemany(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(a int, b varchar(10))")

    params = [(i, str(i)) for i in range(1, 6)]

    cursor.executemany("insert into t1(a, b) values (?,?)", params)

    count = cursor.execute("select count(*) from t1").fetchone()[0]
    assert count == len(params)

    cursor.execute("select a, b from t1 order by a")
    rows = cursor.fetchall()
    assert count == len(rows)

    for param, row in zip(params, rows):
        assert param[0] == row[0]
        assert param[1] == row[1]


def test_executemany_one(cursor: pyodbc.Cursor):
    "Pass executemany a single sequence"
    cursor.execute("create table t1(a int, b varchar(10))")

    params = [(1, "test")]

    cursor.executemany("insert into t1(a, b) values (?,?)", params)

    count = cursor.execute("select count(*) from t1").fetchone()[0]
    assert count == len(params)

    cursor.execute("select a, b from t1 order by a")
    rows = cursor.fetchall()
    assert count == len(rows)

    for param, row in zip(params, rows):
        assert param[0] == row[0]
        assert param[1] == row[1]


def test_executemany_dae_0(cursor: pyodbc.Cursor):
    """
    DAE for 0-length value
    """
    cursor.execute("create table t1(a nvarchar(max))")

    cursor.fast_executemany = True
    cursor.executemany("insert into t1(a) values(?)", [['']])

    assert cursor.execute("select a from t1").fetchone()[0] == ''

    cursor.fast_executemany = False


def test_executemany_failure(cursor: pyodbc.Cursor):
    """
    Ensure that an exception is raised if one query in an executemany fails.
    """
    cursor.execute("create table t1(a int, b varchar(10))")

    params = [(1, 'good'),
              ('error', 'not an int'),
              (3, 'good')]

    with pytest.raises(pyodbc.Error):
        cursor.executemany("insert into t1(a, b) value (?, ?)", params)


def test_row_slicing(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(a int, b int, c int, d int)")
    cursor.execute("insert into t1 values(1,2,3,4)")

    row = cursor.execute("select * from t1").fetchone()

    result = row[:]
    assert result is row

    result = row[:-1]
    assert result == (1, 2, 3)

    result = row[0:4]
    assert result is row


def test_row_repr(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(a int, b int, c int, d varchar(50))")
    cursor.execute("insert into t1 values(1,2,3,'four')")

    row = cursor.execute("select * from t1").fetchone()

    result = str(row)
    assert result == "(1, 2, 3, 'four')"

    result = str(row[:-1])
    assert result == "(1, 2, 3)"

    result = str(row[:1])
    assert result == "(1,)"


def test_concatenation(cursor: pyodbc.Cursor):
    v2 = '0123456789' * 30
    v3 = '9876543210' * 30

    cursor.execute("create table t1(c1 int identity(1, 1), c2 varchar(300), c3 varchar(300))")
    cursor.execute("insert into t1(c2, c3) values (?,?)", v2, v3)

    row = cursor.execute("select c2, c3, c2 + c3 as both from t1").fetchone()

    assert row.both == v2 + v3


def test_view_select(cursor: pyodbc.Cursor):
    # Reported in forum: Can't select from a view?  I think I do this a lot, but another test
    # never hurts.

    # Create a table (t1) with 3 rows and a view (t2) into it.
    cursor.execute("create table t1(c1 int identity(1, 1), c2 varchar(50))")
    for i in range(3):
        cursor.execute("insert into t1(c2) values (?)", f"string{i}")
    cursor.execute("create view t2 as select * from t1")

    # Select from the view
    cursor.execute("select * from t2")
    rows = cursor.fetchall()
    assert rows is not None
    assert len(rows) == 3


def test_autocommit():
    cnxn = connect()
    assert cnxn.autocommit is False
    cnxn = None

    cnxn = connect(autocommit=True)
    assert cnxn.autocommit is True
    cnxn.autocommit = False
    assert cnxn.autocommit is False


def test_sqlserver_callproc(cursor: pyodbc.Cursor):
    try:
        cursor.execute("drop procedure pyodbctest")
        cursor.commit()
    except Exception:
        pass

    cursor.execute("create table t1(s varchar(10))")
    cursor.execute("insert into t1 values(?)", "testing")

    cursor.execute("""
                    create procedure pyodbctest @var1 varchar(32)
                    as
                    begin
                      select s from t1
                    return
                    end
                    """)

    cursor.execute("exec pyodbctest 'hi'")


def test_skip(cursor: pyodbc.Cursor):
    # Insert 1, 2, and 3.  Fetch 1, skip 2, fetch 3.

    cursor.execute("create table t1(id int)")
    for i in range(1, 5):
        cursor.execute("insert into t1 values(?)", i)
    cursor.execute("select id from t1 order by id")
    assert cursor.fetchone()[0] == 1
    cursor.skip(2)
    assert cursor.fetchone()[0] == 4


def test_timeout():
    cnxn = connect()
    assert cnxn.timeout == 0    # defaults to zero (off)

    cnxn.timeout = 30
    assert cnxn.timeout == 30

    cnxn.timeout = 0
    assert cnxn.timeout == 0


def test_sets_execute(cursor: pyodbc.Cursor):
    # Only lists and tuples are allowed.
    cursor.execute("create table t1 (word varchar (100))")

    words = {'a', 'b', 'c'}

    with pytest.raises(pyodbc.ProgrammingError):
        cursor.execute("insert into t1 (word) values (?)", words)

    with pytest.raises(pyodbc.ProgrammingError):
        cursor.executemany("insert into t1 (word) values (?)", words)


def test_row_execute(cursor: pyodbc.Cursor):
    "Ensure we can use a Row object as a parameter to execute"
    cursor.execute("create table t1(n int, s varchar(10))")
    cursor.execute("insert into t1 values (1, 'a')")
    row = cursor.execute("select n, s from t1").fetchone()
    assert row

    cursor.execute("create table t2(n int, s varchar(10))")
    cursor.execute("insert into t2 values (?, ?)", row)


def test_row_executemany(cursor: pyodbc.Cursor):
    "Ensure we can use a Row object as a parameter to executemany"
    cursor.execute("create table t1(n int, s varchar(10))")

    for i in range(3):
        cursor.execute("insert into t1 values (?, ?)", i, chr(ord('a') + i))

    rows = cursor.execute("select n, s from t1").fetchall()
    assert len(rows) != 0

    cursor.execute("create table t2(n int, s varchar(10))")
    cursor.executemany("insert into t2 values (?, ?)", rows)


def test_description(cursor: pyodbc.Cursor):
    "Ensure cursor.description is correct"

    cursor.execute("create table t1(n int, s varchar(8), d decimal(5,2))")
    cursor.execute("insert into t1 values (1, 'abc', '1.23')")
    cursor.execute("select * from t1")

    # (I'm not sure the precision of an int is constant across different versions, bits, so I'm
    # hand checking the items I do know.

    # int
    t = cursor.description[0]
    assert t[0] == 'n'
    assert t[1] is int
    assert t[5] == 0       # scale
    assert t[6] is True    # nullable

    # varchar(8)
    t = cursor.description[1]
    assert t[0] == 's'
    assert t[1] is str
    assert t[4] == 8       # precision
    assert t[5] == 0       # scale
    assert t[6] is True    # nullable

    # decimal(5, 2)
    t = cursor.description[2]
    assert t[0] == 'd'
    assert t[1] == Decimal
    assert t[4] == 5       # precision
    assert t[5] == 2       # scale
    assert t[6] is True    # nullable


def test_cursor_messages_with_print(cursor: pyodbc.Cursor):
    """
    Ensure the Cursor.messages attribute is handled correctly with a simple PRINT statement.
    """
    assert not cursor.messages

    # ascii / extended ascii / unicode / beyond BMP unicode
    for msg in ('hello world', 'a \xeb a', 'b \u0394 b', 'c \U0001F31C c'):
        cursor.execute(f"PRINT N'{msg}'")  # note, unicode literal
        messages = cursor.messages
        assert isinstance(messages, list)
        assert len(messages) == 1
        assert isinstance(messages[0], tuple)
        assert len(messages[0]) == 2
        assert isinstance(messages[0][0], str)
        assert isinstance(messages[0][1], str)
        assert messages[0][0] == '[01000] (0)'
        assert messages[0][1].endswith(msg)

    # maximum size message
    # SQL Server PRINT statements are never more than 8000 characters
    # https://docs.microsoft.com/en-us/sql/t-sql/language-elements/print-transact-sql#remarks
    msg = 'ABCDEFGH' * 1000
    cursor.execute(f"PRINT '{msg}'")  # note, plain ascii literal
    messages = cursor.messages
    assert len(messages) == 1
    assert messages[0][1].endswith(msg)

    # Confirm that the PRINT message is captured when DAE kicks in.
    # https://github.com/mkleehammer/pyodbc/issues/1140
    cursor.execute("PRINT 'HI!'; SELECT ?", "x" * 2001)
    assert len(cursor.messages) == 1
    assert cursor.messages[0][1].endswith("HI!")


@pytest.mark.skipif(IS_FREETDS and DRIVER_VERSION < (1, 5, 15),
                    reason="FreeTDS ignores bind offset")
def test_cursor_messages_with_fast_executemany(cursor: pyodbc.Cursor):
    """
    Ensure the Cursor.messages attribute is set with fast_executemany=True.
    """
    cursor.execute("create table t2(id1 int, id2 int)")
    cursor.commit()

    cursor.fast_executemany = True
    cursor.executemany(
        "print 'hello';insert into t2(id1, id2) values (?, ?)",
        [(10, 11), (20, 21)],
    )
    assert len(cursor.messages) == 2
    assert all(m[1].endswith('hello') for m in cursor.messages)


def test_cursor_messages_with_stored_proc(cursor: pyodbc.Cursor):
    """
    Complex scenario to test the Cursor.messages attribute.
    """
    cursor.execute("""
        create or alter procedure test_cursor_messages as
        begin
            set nocount on;
            print 'Message 1a';
            print 'Message 1b';
            select N'Field 1a' AS F UNION ALL SELECT N'Field 1b';
            select N'Field 2a' AS F UNION ALL SELECT N'Field 2b';
            print 'Message 2a';
            print 'Message 2b';
        end
    """)

    # The messages will look like:
    #
    # [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Message 1a

    # result set 1: messages, rows
    cursor.execute("exec test_cursor_messages")
    vals = [row[0] for row in cursor.fetchall()]
    assert vals == ['Field 1a', 'Field 1b']
    msgs = [
        re.search(r'Message \d[ab]$', m[1]).group(0)
        for m in cursor.messages
    ]
    assert msgs == ['Message 1a', 'Message 1b']

    # result set 2: rows, no messages
    assert cursor.nextset()
    vals = [row[0] for row in cursor.fetchall()]
    assert vals == ['Field 2a', 'Field 2b']
    assert not cursor.messages

    # result set 3: messages, no rows
    assert cursor.nextset()
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.fetchall()
    msgs = [
        re.search(r'Message \d[ab]$', m[1]).group(0)
        for m in cursor.messages
    ]
    assert msgs == ['Message 2a', 'Message 2b']

    # result set 4: no rows, no messages
    assert not cursor.nextset()
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.fetchall()
    assert not cursor.messages


def test_none_param(cursor: pyodbc.Cursor):
    "Ensure None can be used for params other than the first"
    # Some driver/db versions would fail if NULL was not the first parameter because
    # SQLDescribeParam (only used with NULL) could not be used after the first call to
    # SQLBindParameter.  This means None always worked for the first column, but did not work
    # for later columns.
    #
    # If SQLDescribeParam doesn't work, pyodbc would use VARCHAR which almost always worked.
    # However, binary/varbinary won't allow an implicit conversion.

    cursor.execute("create table t1(n int, blob varbinary(max))")
    cursor.execute("insert into t1 values (1, newid())")
    row = cursor.execute("select * from t1").fetchone()
    assert row.n == 1
    assert isinstance(row.blob, bytes)

    sql = "update t1 set n=?, blob=?"
    try:
        cursor.execute(sql, 2, None)
    except pyodbc.DataError:
        if IS_FREETDS:
            # cnxn.getinfo(pyodbc.SQL_DESCRIBE_PARAMETER) returns False for FreeTDS, so pyodbc
            # can't call SQLDescribeParam to get the correct parameter type.  This can lead to
            # errors being returned from SQL Server when sp_prepexec is called, e.g., "Implicit
            # conversion from data type varchar to varbinary(max) is not allowed."
            #
            # So at least verify that the user can manually specify the parameter type
            cursor.setinputsizes([(), (pyodbc.SQL_VARBINARY, None, None)])
            cursor.execute(sql, 2, None)
        else:
            raise
    row = cursor.execute("select * from t1").fetchone()
    assert row.n == 2
    assert row.blob is None


def test_output_conversion():
    def convert1(value):
        # The value is the raw bytes (as a bytes object) read from the
        # database.  We'll simply add an X at the beginning at the end.
        return 'X' + value.decode('latin1') + 'X'

    def convert2(value):
        # Same as above, but add a Y at the beginning at the end.
        return 'Y' + value.decode('latin1') + 'Y'

    cnxn = connect()
    cursor = cnxn.cursor()

    cursor.execute("create table t1(n int, v varchar(10))")
    cursor.execute("insert into t1 values (1, '123.45')")

    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, convert1)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'

    # Clear all conversions and try again.  There should be no Xs this time.
    cnxn.clear_output_converters()
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'

    # Same but clear using remove_output_converter.
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, convert1)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'

    cnxn.remove_output_converter(pyodbc.SQL_VARCHAR)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'

    # Clear via add_output_converter, passing None for the converter function.
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, convert1)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'

    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, None)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'

    # retrieve and temporarily replace converter (get_output_converter)
    #
    #   case_1: converter already registered
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, convert1)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'
    prev_converter = cnxn.get_output_converter(pyodbc.SQL_VARCHAR)
    assert prev_converter is not None
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, convert2)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'Y123.45Y'
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, prev_converter)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'
    #
    #   case_2: no converter already registered
    cnxn.clear_output_converters()
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'
    prev_converter = cnxn.get_output_converter(pyodbc.SQL_VARCHAR)
    assert prev_converter is None
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, convert2)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'Y123.45Y'
    cnxn.add_output_converter(pyodbc.SQL_VARCHAR, prev_converter)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'


def test_too_large(cursor: pyodbc.Cursor):
    """Ensure error raised if insert fails due to truncation"""
    value = 'x' * 1000
    cursor.execute("create table t1(s varchar(800))")

    with pytest.raises(pyodbc.Error):
        cursor.execute("insert into t1 values (?)", value)


def test_row_equal(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(n int, s varchar(20))")
    cursor.execute("insert into t1 values (1, 'test')")
    row1 = cursor.execute("select n, s from t1").fetchone()
    row2 = cursor.execute("select n, s from t1").fetchone()
    assert row1 == row2


def test_row_gtlt(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(n int, s varchar(20))")
    cursor.execute("insert into t1 values (1, 'test1')")
    cursor.execute("insert into t1 values (1, 'test2')")
    rows = cursor.execute("select n, s from t1 order by s").fetchall()
    assert rows[0] < rows[1]
    assert rows[0] <= rows[1]
    assert rows[1] > rows[0]
    assert rows[1] >= rows[0]
    assert rows[0] != rows[1]

    rows = list(rows)
    rows.sort()  # uses <


def test_context_manager_success():
    "Ensure `with` commits if an exception is not raised"
    cnxn = connect()
    cursor = cnxn.cursor()

    cursor.execute("create table t1(n int)")
    cnxn.commit()

    with cnxn:
        cursor.execute("insert into t1 values (1)")

    rows = cursor.execute("select n from t1").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == 1


def test_context_manager_failure(cursor: pyodbc.Cursor):
    "Ensure `with` rolls back if an exception is raised"
    cnxn = connect()
    cursor = cnxn.cursor()

    # We'll insert a row and commit it.  Then we'll insert another row followed by an
    # exception.

    cursor.execute("create table t1(n int)")
    cursor.execute("insert into t1 values (1)")
    cnxn.commit()

    with pytest.raises(pyodbc.Error):
        with cnxn:
            cursor.execute("insert into t1 values (2)")
            cursor.execute("delete from bogus")

    cursor.execute("select max(n) from t1")
    val = cursor.fetchval()
    assert val == 1


def test_untyped_none(cursor: pyodbc.Cursor):
    # From issue 129
    value = cursor.execute("select ?", None).fetchone()[0]
    assert value is None


def test_large_update_nodata(cursor: pyodbc.Cursor):
    cursor.execute('create table t1(a varbinary(max))')
    hundredkb = b'x' * 100 * 1024
    cursor.execute('update t1 set a=? where 1=0', (hundredkb,))


def test_func_param(cursor: pyodbc.Cursor):
    try:
        cursor.execute("drop function func1")
    except Exception:
        pass
    cursor.execute("""
                   create function func1 (@testparam varchar(4))
                   returns @rettest table (param varchar(4))
                   as
                   begin
                       insert @rettest
                       select @testparam
                       return
                   end
                   """)
    cursor.commit()
    value = cursor.execute("select * from func1(?)", 'test').fetchone()[0]
    assert value == 'test'


def test_columns(cursor: pyodbc.Cursor):
    # When using aiohttp, `await cursor.primaryKeys('t1')` was raising the error
    #
    #   Error: TypeError: argument 2 must be str, not None
    #
    # I'm not sure why, but PyArg_ParseTupleAndKeywords fails if you use "|s" for an
    # optional string keyword when calling indirectly.

    cursor.execute("create table t1(a int, b varchar(3), xΏz varchar(4))")

    cursor.columns('t1')
    results = {row.column_name: row for row in cursor}
    row = results['a']
    assert row.type_name == 'int', row.type_name
    row = results['b']
    assert row.type_name == 'varchar'
    assert row.column_size == 3

    # Now do the same, but specifically pass in None to one of the keywords.  Old versions
    # were parsing arguments incorrectly and would raise an error.  (This crops up when
    # calling indirectly like columns(*args, **kwargs) which aiodbc does.)

    cursor.columns('t1', schema=None, catalog=None)
    results = {row.column_name: row for row in cursor}
    row = results['a']
    assert row.type_name == 'int', row.type_name
    row = results['b']
    assert row.type_name == 'varchar'
    assert row.column_size == 3
    row = results['xΏz']
    assert row.type_name == 'varchar'
    assert row.column_size == 4, row.column_size

    for i in range(8, 16):
        table_name = 'pyodbc_89abcdef'[:i]

        cursor.execute(f"""
          IF OBJECT_ID (N'{table_name}', N'U') IS NOT NULL DROP TABLE {table_name};
          CREATE TABLE {table_name} (id INT PRIMARY KEY);
        """)

        col_count = len([col.column_name for col in cursor.columns(table_name)])
        assert col_count == 1

        cursor.execute(f"drop table {table_name}")


def test_table_privileges(cursor: pyodbc.Cursor):
    # Confirm exposure of SQLTablePrivileges.  We're limited in what we can test, as
    # we can't control whether we're running with permission to create users or grant
    # permissions.  We can at least verify that the method generates a results set
    # with the right columns.
    cols = ["table_cat", "table_schem", "table_name", "grantor",
            "grantee", "privilege", "is_grantable"]
    cursor.tablePrivileges()
    names = [col[0] for col in cursor.description]
    assert len(cols) == len(names), "privileges results set has the wrong shape"
    assert cols == names, "unexpected column names for privileges results set"


@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS Unicode handling for catalog functions is unreliable")
def test_statistics_unicode():
    # https://github.com/mkleehammer/pyodbc/issues/1457
    # statistics() passed the table name straight to the ANSI SQLStatistics, mis-encoding a
    # non-ASCII name so the driver matched nothing and returned no rows.  The failure is
    # masked on a *reused* pooled connection -- it only shows on a fresh physical connection
    # -- which is why a plain test in the suite doesn't reliably catch it.  Force a fresh
    # connection with a unique APP= (pooling keys on the connection string), plus a unique
    # table name for good measure.
    suffix = uuid.uuid4().hex
    name = "ランドマーク_" + suffix
    cnxn = pyodbc.connect(CNXNSTR + f";APP=pyodbc_1457_{suffix}", autocommit=True)
    cur = cnxn.cursor()
    cur.execute(f"CREATE TABLE [{name}] (id INT PRIMARY KEY, foo INT)")
    cur.execute(f"CREATE INDEX ix_foo ON [{name}] (foo)")
    try:
        # index_name is column 5 of the SQLStatistics result set
        index_names = {row[5] for row in cur.statistics(name).fetchall() if row[5] is not None}
        assert "ix_foo" in index_names, \
            f"statistics() returned no index info for a Unicode table name; got {index_names}"
    finally:
        cur.execute(f"IF OBJECT_ID(N'[{name}]', N'U') IS NOT NULL DROP TABLE [{name}]")
        cnxn.close()


def test_rowidcolumns(cursor: pyodbc.Cursor):
    # https://github.com/mkleehammer/pyodbc/issues/1421
    # SQL Server returns no row identifiers unless the requested scope is SQL_SCOPE_CURROW.
    cursor.execute("create table t1(id int primary key, ver rowversion, s varchar(10))")

    rows = cursor.rowIdColumns('t1').fetchall()
    assert [row.column_name for row in rows] == ['id']

    rows = cursor.rowVerColumns('t1').fetchall()
    assert [row.column_name for row in rows] == ['ver']


def test_cancel(cursor: pyodbc.Cursor):
    # I'm not sure how to reliably cause a hang to cancel, so for now we'll settle with
    # making sure SQLCancel is called correctly.
    cursor.execute("select 1")
    cursor.cancel()


@pytest.mark.parametrize('close_connection', [False, True])
def test_cancel_while_closing(close_connection):
    # https://github.com/mkleehammer/pyodbc/issues/1522
    # cancel() is called from another thread than the one using the cursor.  Closing the
    # cursor or its connection meanwhile must not free the statement handle cancel() is using.
    # cancel() should raise ProgrammingError once the cursor is closed, and nothing else.
    errors = []
    for _ in range(100):
        cnxn = connect(autocommit=True)
        cur = cnxn.cursor()
        started = threading.Event()

        def cancel():
            started.set()
            try:
                while True:
                    cur.cancel()
            except pyodbc.ProgrammingError:
                pass
            except Exception as ex:  # pylint: disable=broad-exception-caught
                errors.append(ex)

        t = threading.Thread(target=cancel)
        t.start()
        started.wait()
        if close_connection:
            cnxn.close()
        else:
            cur.close()
            cnxn.close()
        t.join()

    assert not errors


def test_emoticons_as_parameter(cursor: pyodbc.Cursor):
    # https://github.com/mkleehammer/pyodbc/issues/423
    #
    # When sending a varchar parameter, pyodbc is supposed to set ColumnSize to the number
    # of characters.  Ensure it works even with 4-byte characters.
    #
    # http://www.fileformat.info/info/unicode/char/1f31c/index.htm

    v = "x \U0001F31C z"

    cursor.execute("create table t1(s nvarchar(100))")
    cursor.execute("insert into t1 values (?)", v)

    result = cursor.execute("select s from t1").fetchone()[0]

    assert result == v


def test_emoticons_as_literal(cursor: pyodbc.Cursor):
    # similar to `test_emoticons_as_parameter`, above, except for Unicode literal
    #
    # http://www.fileformat.info/info/unicode/char/1f31c/index.htm

    # FreeTDS ODBC issue fixed in version 1.1.23
    # https://github.com/FreeTDS/freetds/issues/317

    v = "x \U0001F31C z"

    cursor.execute("create table t1(s nvarchar(100))")
    cursor.execute(f"insert into t1 values (N'{v}')")

    result = cursor.execute("select s from t1").fetchone()[0]

    assert result == v


_BCP_SKIP = 'BCP requires the Microsoft ODBC Driver 13 or later for SQL Server'


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_low_level_api(bcp_cursor: pyodbc.Cursor):
    """The Connection.bcp_* methods load every host type, with NULLs, and report row counts."""
    cur = bcp_cursor
    cur.execute("""
        create table t1(i2 smallint, i4 int, i8 bigint, f4 real, f8 float, b bit,
                        n nvarchar(max), c varchar(20), v varbinary(20), u uniqueidentifier)
    """)
    cnxn = cur.connection
    types = [pyodbc.SQLINT2, pyodbc.SQLINT4, pyodbc.SQLINT8, pyodbc.SQLFLT4, pyodbc.SQLFLT8,
             pyodbc.SQLBIT, pyodbc.SQLNCHAR, pyodbc.SQLCHARACTER, pyodbc.SQLBINARY,
             pyodbc.SQLUNIQUEID]
    text = "Zürich 東京 \U0001D518"
    rows = [
        (1, 2, 2**40, 1.5, 0.1, True, text, "abc", b"\x00\xff", uuid.UUID(int=1)),
        (None,) * 10,
        (-1, -2, -3, -0.5, 1e300, False, "", b"xyz", bytearray(), uuid.UUID(int=2).bytes_le),
    ]
    cnxn.bcp_init("t1", keep_nulls=True)
    ctx = cnxn.bcp_bind_columns(types)
    for row in rows[:2]:
        cnxn.bcp_setrow(ctx, row)
        cnxn.bcp_sendrow()
    assert cnxn.bcp_batch(ctx) == 2
    with bcp_connect() as observer:
        assert observer.execute("select count(*) from t1").fetchval() == 2
    cnxn.bcp_setrow(ctx, list(rows[2]))
    cnxn.bcp_sendrow()
    assert cnxn.bcp_done() == 1

    stored = [tuple(r) for r in cur.execute("select * from t1")]
    assert stored[0] == (1, 2, 2**40, 1.5, 0.1, True, text, "abc", b"\x00\xff",
                         "00000000-0000-0000-0000-000000000001")
    assert stored[1] == (None,) * 10
    assert stored[2] == (-1, -2, -3, -0.5, 1e300, False, "", "xyz", b"",
                         "00000000-0000-0000-0000-000000000002")


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_low_level_api_manual_commit(bcp_cursor: pyodbc.Cursor):
    """In manual-commit mode a low-level session's rows join the open transaction."""
    bcp_cursor.execute("create table t1(id int)")
    cnxn = bcp_connect(autocommit=False)
    try:
        cnxn.bcp_init("t1")
        ctx = cnxn.bcp_bind_columns([pyodbc.SQLINT4])
        for i in (1, 2):
            cnxn.bcp_setrow(ctx, (i,))
            cnxn.bcp_sendrow()
        assert cnxn.bcp_done() == 2
        assert cnxn.execute("select count(*) from t1").fetchval() == 2
        cnxn.rollback()
        assert bcp_cursor.execute("select count(*) from t1").fetchval() == 0
    finally:
        cnxn.close()


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_low_level_api_misuse(bcp_cursor: pyodbc.Cursor):
    """Misuse of the Connection.bcp_* methods raises instead of corrupting data or memory."""
    cur = bcp_cursor
    cur.execute("create table t1(c varchar(10), b bit)")
    cnxn = cur.connection
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_sendrow()
    with pytest.raises(ValueError):
        cnxn.bcp_init("t1", direction=2)

    cnxn.bcp_init("t1")
    with pytest.raises(ValueError):
        cnxn.bcp_bind_columns([12345])
    ctx = cnxn.bcp_bind_columns([pyodbc.SQLCHARACTER, pyodbc.SQLBIT])
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_bind_columns([pyodbc.SQLCHARACTER, pyodbc.SQLBIT])
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_sendrow()
    cnxn.bcp_setrow(ctx, ("z", False))
    with pytest.raises(ValueError):
        cnxn.bcp_setrow(ctx, ("é", True))
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_sendrow()
    with pytest.raises(ValueError):
        cnxn.bcp_setrow(ctx, ("a", 5))
    with pytest.raises(TypeError):
        cnxn.bcp_setrow(ctx, ("a",))
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.autocommit = False
    cnxn.bcp_setrow(ctx, ("a", True))
    del ctx
    gc.collect()
    cnxn.bcp_sendrow()
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_sendrow()
    assert cnxn.bcp_done() == 1
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_done()

    other = bcp_connect()
    other.bcp_init("t1")
    stale = other.bcp_bind_columns([pyodbc.SQLCHARACTER, pyodbc.SQLBIT])
    cnxn.bcp_init("t1")
    with pytest.raises(ValueError):
        cnxn.bcp_setrow(stale, ("x", True))
    cnxn.bcp_done()
    other.bcp_setrow(stale, ("b", False))
    other.bcp_sendrow()
    other.close()
    with pytest.raises(pyodbc.ProgrammingError):
        other.bcp_setrow(stale, ("c", True))
    cur.execute("set lock_timeout 5000")
    assert cur.execute("select count(*) from t1").fetchval() == 1


class _ClosesConnection:
    """A value whose conversion closes a connection, as a hostile __float__ might."""

    def __init__(self, cnxn: pyodbc.Connection) -> None:
        self.cnxn = cnxn

    def __float__(self) -> float:
        self.cnxn.close()
        return 1.0


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_conversion_that_closes_the_connection(bcp_cursor: pyodbc.Cursor):
    """
    A value whose conversion closes the connection mid-row raises ProgrammingError instead of
    using the connection's freed state.
    """
    bcp_cursor.execute("create table t1(f float, s nvarchar(10))")
    victim = bcp_connect()
    victim.bcp_init("t1")
    ctx = victim.bcp_bind_columns([pyodbc.SQLFLT8, pyodbc.SQLNCHAR])
    victim.bcp_setrow(ctx, (None, "first"))
    with pytest.raises(pyodbc.ProgrammingError):
        victim.bcp_setrow(ctx, (_ClosesConnection(victim), "second"))
    assert victim.closed


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_closing_from_two_threads(bcp_cursor: pyodbc.Cursor):
    """
    Two threads closing a connection with a bulk copy open end the copy once, storing none of
    its rows, and the thread that comes second raises ProgrammingError or does nothing.
    """
    bcp_cursor.execute("create table t1(id int)")
    finished = []

    def close(cnxn: pyodbc.Connection, ready: threading.Barrier) -> None:
        ready.wait()
        try:
            cnxn.close()
        except pyodbc.ProgrammingError:
            pass
        finished.append(cnxn)

    for _ in range(50):
        cnxn = bcp_connect()
        cnxn.bcp_init("t1")
        ctx = cnxn.bcp_bind_columns([pyodbc.SQLINT4])
        cnxn.bcp_setrow(ctx, (1,))
        cnxn.bcp_sendrow()
        ready = threading.Barrier(2)
        threads = [threading.Thread(target=close, args=(cnxn, ready)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert cnxn.closed
    assert len(finished) == 100
    assert bcp_cursor.execute("select count(*) from t1").fetchval() == 0


class _HostType:
    """A host type whose __index__ runs `action` first, as a hostile int-like value might."""

    def __init__(self, host_type: int, action: Callable[[], object]) -> None:
        self.host_type = host_type
        self.action = action

    def __index__(self) -> int:
        self.action()
        return self.host_type


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_bind_columns_reads_its_types_once(bcp_cursor: pyodbc.Cursor):
    """
    bcp_bind_columns binds the types it was given even when reading one empties the list, and
    raises when reading one closes the connection.
    """
    bcp_cursor.execute("create table t1(a int, b int)")
    cnxn = bcp_connect()
    types: list = [None, pyodbc.SQLINT4]
    types[0] = _HostType(pyodbc.SQLINT4, types.clear)
    cnxn.bcp_init("t1")
    ctx = cnxn.bcp_bind_columns(types)
    cnxn.bcp_setrow(ctx, (1, 2))
    cnxn.bcp_sendrow()
    assert cnxn.bcp_done() == 1

    cnxn.bcp_init("t1")
    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.bcp_bind_columns([_HostType(pyodbc.SQLINT4, cnxn.close), pyodbc.SQLINT4])
    assert cnxn.closed
    assert [tuple(row) for row in bcp_cursor.execute("select a, b from t1")] == [(1, 2)]


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_autocommit_is_checked_after_its_value(bcp_cursor: pyodbc.Cursor):
    """Setting autocommit to a value whose truth test opens a BCP session raises."""
    bcp_cursor.execute("create table t1(a int)")
    cnxn = bcp_connect()

    class OpensSession:
        def __bool__(self) -> bool:
            cnxn.bcp_init("t1")
            return False

    with pytest.raises(pyodbc.ProgrammingError):
        cnxn.autocommit = OpensSession()
    assert cnxn.autocommit
    cnxn.bcp_done()
    cnxn.close()


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_init_table_name_and_hints(bcp_cursor: pyodbc.Cursor):
    """
    A table name or hints with a NUL raise rather than reach the driver cut short, and hints
    naming a non-ASCII column reach the server intact: rows out of an ORDER hint's order fail.
    """
    cur = bcp_cursor
    cur.execute("create table t1(Größe int primary key)")
    cnxn = cur.connection
    with pytest.raises(ValueError):
        cnxn.bcp_init("t1\x00other")
    with pytest.raises(ValueError):
        cnxn.bcp_init("t1", hints="TABLOCK\x00")
    for rows in ((1, 2), (4, 3)):
        cnxn.bcp_init("t1", hints="ORDER([Größe] ASC)")
        ctx = cnxn.bcp_bind_columns([pyodbc.SQLINT4])
        for i in rows:
            cnxn.bcp_setrow(ctx, (i,))
            cnxn.bcp_sendrow()
        if rows == (1, 2):
            assert cnxn.bcp_done() == 2
        else:
            with pytest.raises(pyodbc.ProgrammingError, match="sorted"):
                cnxn.bcp_done()
    assert [row[0] for row in cur.execute("select Größe from t1 order by 1")] == [1, 2]


@pytest.mark.skipif(not IS_BCP_DRIVER, reason=_BCP_SKIP)
def test_bcp_low_level_api_batch_rows(bcp_cursor: pyodbc.Cursor):
    """bcp_init's batch_rows ends a batch every batch_rows rows, and a failing batch raises."""
    cur = bcp_cursor
    cur.execute("create table t1(id int primary key)")
    cnxn = cur.connection
    cnxn.bcp_init("t1", batch_rows=2)
    ctx = cnxn.bcp_bind_columns([pyodbc.SQLINT4])
    with pytest.raises(pyodbc.IntegrityError):
        for i in (1, 2, 3, 3):
            cnxn.bcp_setrow(ctx, (i,))
            cnxn.bcp_sendrow()
    cnxn.bcp_done()
    assert [r[0] for r in cur.execute("select id from t1 order by id")] == [1, 2]


def _test_tvp(cursor: pyodbc.Cursor, diff_schema):
    # Test table value parameters (TVP).  I like the explanation here:
    #
    # https://www.mssqltips.com/sqlservertip/1483/using-table-valued-parameters-tvp-in-sql-server/
    #
    # "At a high level the TVP allows you to populate a table declared as a T-SQL variable,
    #  then pass that table as a parameter to a stored procedure or function."
    #
    # "The TVP must be declared READONLY.  You cannot perform any DML (i.e. INSERT, UPDATE,
    #  DELETE) against the TVP; you can only reference it in a SELECT statement."
    #
    # In this test we'll create a table, pass it to a stored procedure, and have the stored
    # procedure simply return the rows from the TVP.
    #
    # Apparently the way pyodbc knows something is a TVP is because it is in a sequence.  I'm
    # not sure I like that as it is very generic and specific to SQL Server.  It would be wiser
    # to define a wrapper pyodbc.TVP or pyodbc.Table object, similar to the DB APIs `Binary`
    # object.

    procname = 'SelectTVP'
    typename = 'TestTVP'

    if diff_schema:
        schemaname = 'myschema'
        procname = schemaname + '.' + procname
        typenameonly = typename
        typename = schemaname + '.' + typename

    # (Don't use "if exists" since older SQL Servers don't support it.)
    try:
        cursor.execute("drop procedure " + procname)
    except Exception:
        pass
    try:
        cursor.execute("drop type " + typename)
    except Exception:
        pass
    if diff_schema:
        try:
            cursor.execute("drop schema " + schemaname)
        except Exception:
            pass
    cursor.commit()

    if diff_schema:
        cursor.execute("CREATE SCHEMA myschema")
        cursor.commit()

    cursor.execute(
        f"""
        CREATE TYPE {typename} AS TABLE(
                c01 VARCHAR(255),
                c02 VARCHAR(MAX),
                c03 VARBINARY(255),
                c04 VARBINARY(MAX),
                c05 BIT,
                c06 DATE,
                c07 TIME,
                c08 DATETIME2(5),
                c09 BIGINT,
                c10 FLOAT,
                c11 NUMERIC(38, 24),
                c12 UNIQUEIDENTIFIER)
        """)
    cursor.commit()
    cursor.execute(
        f"""
        CREATE PROCEDURE {procname} @TVP {typename} READONLY
          AS SELECT * FROM @TVP;
        """)
    cursor.commit()

    # The values aren't exactly VERY_LONG_LEN but close enough and *significantly* faster than
    # the loop we had before.
    VERY_LONG_LEN = 2000000
    long_string         = ''.join(chr(i) for i in range(32, 127))  # printable characters
    long_bytearray      = bytes(list(range(255)))
    very_long_string    = long_string * (VERY_LONG_LEN // len(long_string))
    very_long_bytearray = long_bytearray * (VERY_LONG_LEN // len(long_bytearray))

    params = [
        # Four rows with all of the types in the table defined above.
        (None, None, None, None, None, None, None, None, None, None, None, None),
        (
            'abc', 'abc',
            bytes([0xD1, 0xCE, 0xFA, 0xCE]),
            bytes([0x0F, 0xF1, 0xCE, 0xCA, 0xFE]), True,
            date(1997, 8, 29), time(9, 13, 39),
            datetime(2018, 11, 13, 13, 33, 26, 298420),
            1234567, 3.14, Decimal('31234567890123.141243449787580175325274'),
            uuid.UUID('4fe34a93-e574-04cc-200a-353f0d1770b1'),
        ),
        (
            '', '',
            bytes([0x00, 0x01, 0x02, 0x03, 0x04]),
            bytes([0x00, 0x01, 0x02, 0x03, 0x04, 0x05]), False,
            date(1, 1, 1), time(0, 0, 0),
            datetime(1, 1, 1, 0, 0, 0, 0),
            -9223372036854775808, -1.79E+308, Decimal('0.000000000000000000000001'),
            uuid.UUID('33f7504c-2bac-1b83-01d1-7434a7ba6a17'),
        ),
        (
            long_string, very_long_string,
            bytes(long_bytearray), bytes(very_long_bytearray), True,
            date(9999, 12, 31), time(23, 59, 59),
            datetime(9999, 12, 31, 23, 59, 59, 999990),
            9223372036854775807, 1.79E+308, Decimal('99999999999999.999999999999999999999999'),
            uuid.UUID('ffffffff-ffff-ffff-ffff-ffffffffffff'),
        )
    ]

    if diff_schema:
        p1 = [[typenameonly, schemaname] + params]
    else:
        p1 = [params]

    saved_native_uuid = pyodbc.native_uuid
    try:
        pyodbc.native_uuid = True
        result_array = [tuple(row) for row in cursor.execute(f"exec {procname} ?", p1).fetchall()]
    finally:
        pyodbc.native_uuid = saved_native_uuid

    # The values make it very difficult to troubleshoot if something is wrong, so instead of
    # asserting they are the same, we'll walk them if there is a problem to identify which is
    # wrong.
    for row, param in zip(result_array, params):
        if row != param:
            for r, p in zip(row, param):
                assert r == p

    # Now test with zero rows.

    params = []
    p1 = [params]
    if diff_schema:
        p1 = [[typenameonly, schemaname] + params]
    else:
        p1 = [params]
    result_array = cursor.execute(f"exec {procname} ?", p1).fetchall()
    assert result_array == params


@pytest.mark.skipif(IS_FREETDS, reason='FreeTDS does not support TVP')
def test_tvp(cursor: pyodbc.Cursor):
    _test_tvp(cursor, False)


@pytest.mark.skipif(IS_FREETDS, reason='FreeTDS does not support TVP')
def test_tvp_diffschema(cursor: pyodbc.Cursor):
    _test_tvp(cursor, True)


def _test_scanning_all_tvp_rows(cursor: pyodbc.Cursor, data):
    # Make sure we check all the rows of the TVP before binding.
    # Splitting into multiple tests to prevent one failure from
    # masking other problems.
    procname = "SelectFromScannedTVP"
    typename = "TestTVPForScanning"
    try:
        cursor.execute(f"DROP PROCEDURE {procname}")
    except pyodbc.ProgrammingError:
        pass
    try:
        cursor.execute(f"DROP TYPE {typename}")
    except pyodbc.ProgrammingError:
        pass
    cursor.execute(f"CREATE TYPE {typename} AS TABLE(val DECIMAL(20,4))")
    cursor.execute(f"""\
        CREATE PROCEDURE {procname}
            @TVP {typename} READONLY
        AS
        BEGIN
            SET NOCOUNT ON;
            SELECT * FROM @TVP;
        END
        """)
    cursor.commit()
    cursor.execute(f"EXEC {procname} ?", [data])
    results = [list(row) for row in cursor.fetchall()]
    assert results == data
    cursor.execute(f"DROP PROCEDURE {procname}")
    cursor.execute(f"DROP TYPE {typename}")
    cursor.commit()


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason='FreeTDS does not support TVP')
def test_tvp_decimal_mixed_precision(cursor: pyodbc.Cursor):
    """Test for https://github.com/mkleehammer/pyodbc/issues/996."""
    _test_scanning_all_tvp_rows(cursor, [[Decimal("4.0000")], [Decimal("25.000")]])


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason='FreeTDS does not support TVP')
def test_tvp_decimal_mixed_scale(cursor: pyodbc.Cursor):
    """Test the different number decimal digits, but same number of integer digits."""
    _test_scanning_all_tvp_rows(cursor, [[Decimal("4.000")], [Decimal("4.0000")]])


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason='FreeTDS does not support TVP')
def test_tvp_decimal_mixed_shape(cursor: pyodbc.Cursor):
    """Test same number of digits, shifting decimal point.

    See the lengthy comment in the code for BindTVPColumns().
    """
    _test_scanning_all_tvp_rows(cursor, [[Decimal("4.0000")], [Decimal("40.000")]])
    _test_scanning_all_tvp_rows(cursor, [[Decimal("40.000")], [Decimal("4.0000")]])


def _test_tvp_with_nulls_cleanup(cursor: pyodbc.Cursor, procname: str, typename: str):
    """Leave the forest as pristine as you found it."""

    cursor.execute(f"""\
        IF OBJECT_ID(N'dbo.{procname}', N'P') IS NOT NULL
        DROP PROCEDURE dbo.{procname};
    """)
    cursor.execute(f"""
        IF TYPE_ID(N'dbo.{typename}') IS NOT NULL
            DROP TYPE dbo.{typename};
    """)


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS does not support TVP")
def test_tvp_with_nulls(cursor: pyodbc.Cursor):
    """Make sure NULL values in a TVP don't crash the interpreter."""

    # Start with a clean slate.
    typename = "typeTestNullsInTVP"
    procname = "spTestNullsInTVP"
    _test_tvp_with_nulls_cleanup(cursor, procname, typename)

    # Create the custom type and stored procedure.
    ncols = 100
    cols = ", ".join([f"col_{c:03d} DECIMAL(36,20)" for c in range(1, ncols+1)])
    cursor.execute(f"CREATE TYPE dbo.{typename} AS TABLE ({cols})")
    cursor.execute(f"""\
        CREATE PROCEDURE dbo.{procname}
            @data dbo.{typename} READONLY
        AS
        BEGIN
            RETURN 0;
        END;
    """)
    cursor.commit()

    # Invoke the stored procedure.
    tvp: list[list] = [[3.14159] * ncols, [None] * ncols]
    cursor.execute(f"EXEC [dbo].{procname} @data=?", [tvp])
    gc.collect()

    # Be a good digital citizen.
    _test_tvp_with_nulls_cleanup(cursor, procname, typename)
    cursor.commit()


@pytest.fixture
def tvp_count_proc(cursor: pyodbc.Cursor) -> Iterator[str]:
    """A procedure taking a one-int-column TVP and returning its row count."""
    cursor.execute("drop procedure if exists tvp_count_p")
    cursor.execute("drop type if exists tvp_count_t")
    cursor.execute("create type tvp_count_t as table (n int)")
    cursor.execute("create procedure tvp_count_p @t tvp_count_t readonly"
                   " as select count(*) from @t")
    cursor.commit()
    yield "{call tvp_count_p(?)}"
    cursor.execute("drop procedure if exists tvp_count_p")
    cursor.execute("drop type if exists tvp_count_t")
    cursor.commit()


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS does not support TVP")
def test_tvp_name_errors(cursor: pyodbc.Cursor, tvp_count_proc: str):
    """Type and schema names that can't be used raise instead of crashing."""
    rows = ["tvp_count_t", "dbo", (1,), (2,)]
    assert cursor.execute(tvp_count_proc, (rows,)).fetchval() == 2

    with pytest.raises(TypeError, match="must be str"):
        cursor.execute(tvp_count_proc, ([b"tvp_count_t", "dbo", (1,)],))
    with pytest.raises(TypeError, match="must be str"):
        cursor.execute(tvp_count_proc, (["tvp_count_t", b"dbo", (1,)],))
    with pytest.raises(UnicodeEncodeError):
        cursor.execute(tvp_count_proc, (["tvp_count_t\ud800", "dbo", (1,)],))


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS does not support TVP")
def test_tvp_empty_first_row(cursor: pyodbc.Cursor, tvp_count_proc: str):
    """An empty first row followed by a non-empty one is a shape error, not a crash."""
    with pytest.raises(pyodbc.ProgrammingError, match="same size"):
        cursor.execute(tvp_count_proc, (["tvp_count_t", "dbo", (), (1,)],))


@pytest.mark.skipif(SQLSERVER_YEAR < 2000, reason='sql_variant not supported until 2000')
def test_sql_variant(cursor: pyodbc.Cursor):
    """
    Tests decoding of the sql_variant data type as performed by the GetData_SqlVariant() method.
    """

    cursor.execute("create table t1 (a sql_variant)")

    # insert a number of values of disparate types. this is not exhaustive as not all
    # types that can be contained within a sql_variant field are supported by pyodbc
    cursor.execute("insert into t1 values (456.7)")
    cursor.execute("insert into t1 values ('a string')")
    cursor.execute("insert into t1 values (CAST('2024-06-03' AS DATE))")
    cursor.execute("insert into t1 values (CAST('2024-06-03 23:46:03.000' AS DATETIME))")
    cursor.execute("insert into t1 values (CAST('binary data' AS VARBINARY(200)))")
    cursor.execute(
        "insert into t1 values (CAST('0592b437-745f-4b2c-a997-97022c624cf6' AS UNIQUEIDENTIFIER))"
    )

    # Expected behavior depends on this flag being set.
    saved_native_uuid = pyodbc.native_uuid
    try:
        pyodbc.native_uuid = True
        results = [record[0] for record in cursor.execute("select a from t1").fetchall()]
    finally:
        pyodbc.native_uuid = saved_native_uuid

    # Ensure all of the fetched values have the expected types.
    for index, assertion_tuple in enumerate(
        [
            (Decimal, Decimal("456.7")),
            (str, "a string"),
            (date, date(2024, 6, 3)),
            (datetime, datetime(2024, 6, 3, 23, 46, 3)),
            (bytes, b'binary data'),
            (uuid.UUID, uuid.UUID("0592b437-745f-4b2c-a997-97022c624cf6"))
        ]
    ):
        # pylint: disable=unidiomatic-typecheck
        expected_type, expected_value = assertion_tuple

        assert type(results[index]) is expected_type
        assert results[index] == expected_value


@pytest.mark.skipif(SQLSERVER_YEAR < 2000, reason='sql_variant not supported until 2000')
def test_sql_variant_null(cursor: pyodbc.Cursor):
    "A NULL sql_variant reads as None, in any row"
    cursor.execute("create table t1 (id int, a sql_variant)")
    cursor.execute("""
        insert into t1 values
            (1, null),
            (2, cast(cast('2024-06-03 23:46:03' as datetime) as sql_variant)),
            (3, null),
            (4, cast('a string' as sql_variant)),
            (5, null)
        """)
    rows = cursor.execute("select a from t1 order by id").fetchall()
    assert [row[0] for row in rows] == [None, datetime(2024, 6, 3, 23, 46, 3), None,
                                        'a string', None]


def test_rows_as_dicts(cursor: pyodbc.Cursor):
    """Test enhancement for ticket #171"""

    # Create and populate a test table.
    cursor.execute("create table t1 (id int, name varchar(20))")
    cursor.execute("insert into t1 values (42, 'Kathleen')")

    # Verify the default behavior
    assert cursor.rows_as_dicts is False
    row = cursor.execute("select * from t1").fetchone()
    assert not isinstance(row, dict)
    assert isinstance(row, pyodbc.Row)
    assert isinstance(row[0], int)
    assert isinstance(row[1], str)
    assert len(row) == 2
    with pytest.raises(TypeError, match="row indices must be integers"):
        print(row["name"])

    # Test the dict option
    cursor.rows_as_dicts = True
    row = cursor.execute("select * from t1").fetchone()
    assert not isinstance(row, pyodbc.Row)
    assert isinstance(row, dict)
    assert row == {"id": 42, "name": "Kathleen"}
    assert isinstance(row["id"], int)
    assert isinstance(row["name"], str)
    assert len(row) == 2
    with pytest.raises(KeyError):
        print(row[1])

    # Test aliasing
    row = cursor.execute("select name as n1, name as n2 from t1").fetchone()
    assert len(row) == 2
    assert row == {"n1": "Kathleen", "n2": "Kathleen"}
    with pytest.raises(KeyError):
        print(row["name"])

    # Test with a duplicate name
    row = cursor.execute("select name, name from t1").fetchone()
    assert len(row) == 1
    assert row == {"name": "Kathleen"}


def test_handles(cursor: pyodbc.Cursor):
    """Test the exposed native ODBC handles"""

    conn = cursor.connection
    for handle in (pyodbc.henv, conn.hdbc, cursor.hstmt):
        assert isinstance(handle, ctypes.c_void_p)
        with pytest.raises(TypeError):
            if handle > 42:
                print("we should never get here")
    cursor.close()
    assert not isinstance(cursor.hstmt, ctypes.c_void_p)
    assert cursor.hstmt is None
    assert isinstance(conn.hdbc, ctypes.c_void_p)
    conn.close()
    assert not isinstance(conn.hdbc, ctypes.c_void_p)
    assert conn.hdbc is None


def get_sqlserver_version(cursor: pyodbc.Cursor):

    """
    Returns the major version: 8-->2000, 9-->2005, 10-->2008
    """
    cursor.execute("exec master..xp_msver 'ProductVersion'")
    row = cursor.fetchone()
    return int(row.Character_Value.split('.', 1)[0])


@lru_cache
def _generate_str(length, encoding=None):
    """
    Returns either a string or bytes, depending on whether encoding is provided,
    that is `length` elements long.

    If length is None, None is returned.  This simplifies the tests by letting us put None into
    an array of other lengths and pass them here, moving the special case check into one place.
    """
    if length is None:
        return None

    # Put non-ASCII characters at the front so we don't end up chopping one in half in a
    # multi-byte encoding like UTF-8.

    v = 'á'

    remaining = max(0, length - len(v))
    if remaining:
        seed = '0123456789-abcdefghijklmnopqrstuvwxyz-'

        if remaining <= len(seed):
            v += seed
        else:
            c = (remaining + len(seed) - 1 // len(seed))
            v += seed * c

    if encoding:
        v = v.encode(encoding)

    # We chop *after* encoding because if we are encoding then we want bytes.
    v = v[:length]

    return v


def test_set_string_attr(cursor: pyodbc.Cursor):
    """Confirm that set_attr() now accepts string values.

    See https://github.com/mkleehammer/pyodbc/issues/505
    """
    original_db = cursor.execute("SELECT db_name()").fetchval()
    assert original_db != "master"
    cursor.connection.set_attr(pyodbc.SQL_ATTR_CURRENT_CATALOG, "master")
    new_db = cursor.execute("SELECT db_name()").fetchval()
    assert new_db == "master"


@pytest.fixture
def tvp_binary_proc(cursor: pyodbc.Cursor) -> Iterator[str]:
    """A procedure taking a one-varbinary-column TVP and returning its rows."""
    cursor.execute("drop procedure if exists tvp_binary_p")
    cursor.execute("drop type if exists tvp_binary_t")
    cursor.execute("create type tvp_binary_t as table (id int, b varbinary(100))")
    cursor.execute("create procedure tvp_binary_p @t tvp_binary_t readonly"
                   " as select id, b from @t order by id")
    cursor.commit()
    yield "{call tvp_binary_p(?)}"
    cursor.execute("drop procedure if exists tvp_binary_p")
    cursor.execute("drop type if exists tvp_binary_t")
    cursor.commit()


class _FreshValuesRow:
    "A TVP row that builds new value objects every time one is read"
    def __init__(self, n):
        self.n = n

    def __len__(self):
        return 2

    def __getitem__(self, i):
        if i == 0:
            return self.n + 1000000
        if i == 1:
            return b"value-%d-" % self.n + b"x" * 50
        raise IndexError(i)


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS does not support TVP")
def test_tvp_rows_with_fresh_values(cursor: pyodbc.Cursor, tvp_binary_proc: str):
    "Values are kept alive until the driver has read them"
    rows = [_FreshValuesRow(n) for n in range(5)]
    result = cursor.execute(tvp_binary_proc, (rows,)).fetchall()
    assert [tuple(r) for r in result] == [(row[0], row[1]) for row in rows]


class _ShapeShiftingRow:
    "A TVP row that reports two columns when bound and four when executed"
    def __init__(self):
        self.len_calls = 0

    def __len__(self):
        self.len_calls += 1
        return 2 if self.len_calls == 1 else 4

    def __getitem__(self, i):
        if i >= 4:
            raise IndexError(i)
        return 1 if i == 0 else b"x"


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS does not support TVP")
def test_tvp_row_changes_size(cursor: pyodbc.Cursor, tvp_binary_proc: str):
    "A row whose length changes after binding raises instead of overrunning the bindings"
    with pytest.raises(pyodbc.ProgrammingError, match="same size"):
        cursor.execute(tvp_binary_proc, ([_ShapeShiftingRow()],))


def test_decimal_mode_default(cursor: pyodbc.Cursor):
    assert cursor.connection.decimal_mode == 'binary'


@pytest.mark.parametrize("initsize", [1, 2, 3, 5])
def test_readvar_initsize_tiny(cursor: pyodbc.Cursor, initsize):
    # A buffer smaller than one character plus the terminator made the driver write before the
    # buffer, and an odd size split UTF-16 characters.
    cursor.execute("create table t1(n nvarchar(max), v varchar(max), b varbinary(max))")
    values = [("abcdéfghij", "abcdefghij", b"0123456789"), ("x", "x", b"x"), ("", "", b"")]
    for value in values:
        cursor.execute("insert into t1 values (?, ?, ?)", *value)
    cursor.connection.readvar_initsize = initsize
    rows = cursor.execute("select n, v, b from t1 order by len(v) desc").fetchall()
    assert [tuple(row) for row in rows] == values


@pytest.mark.parametrize("length", [1022, 1023, 1024, 2000])
def test_long_diagnostic_messages(cursor: pyodbc.Cursor, length):
    # Messages longer than the initial 1023-character buffer are read again with a larger one.
    text = "x" * (length - 1) + "z"
    with pytest.raises(pyodbc.ProgrammingError) as info:
        cursor.execute(f"raiserror('{text}', 16, 1)")
    assert text in str(info.value)

    cursor.execute(f"print '{text}'")
    assert any(m[1].endswith(text) for m in cursor.messages)


class _BadTupleDecimal(Decimal):
    "A Decimal whose as_tuple() returns the given tuple"
    def __new__(cls, value, parts):
        d = super().__new__(cls, value)
        d.parts = parts
        return d

    def as_tuple(self):
        return self.parts


_BAD_DECIMAL_PARTS = [
    pytest.param((-5, (1,), 0), id="negative-sign"),
    pytest.param((2, (1,), 0), id="large-sign"),
    pytest.param((0, (99,), 0), id="digit-too-large"),
    pytest.param((0, (-1,), 0), id="negative-digit"),
    pytest.param((0, ("1",), 0), id="str-digit"),
    pytest.param((0, (), 0), id="no-digits"),
    pytest.param((0, (1, 2)), id="short-tuple"),
]


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("parts", _BAD_DECIMAL_PARTS)
def test_decimal_subclass_bad_as_tuple(cursor: pyodbc.Cursor, fast, parts):
    "A Decimal subclass whose as_tuple() returns nonsense raises instead of corrupting memory"
    cursor.execute("create table t1(v decimal(18, 2))")
    cursor.fast_executemany = fast
    with pytest.raises(TypeError, match="as_tuple"):
        cursor.executemany("insert into t1 values (?)", [(_BadTupleDecimal("1", parts),)])


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("exp, match", [
    (2**62, "Numeric overflow"),
    (2**70, "Numeric overflow"),
    (-2**70, "digits after the decimal point"),
])
def test_decimal_subclass_huge_exponent(cursor: pyodbc.Cursor, fast, exp, match):
    """An exponent larger than any Decimal's, from a subclass, raises instead of overflowing,
    with the same error whether or not it fits a Py_ssize_t."""
    cursor.execute("create table t1(v decimal(18, 2))")
    cursor.fast_executemany = fast
    value = _BadTupleDecimal("1", (0, (1,), exp))
    with pytest.raises(pyodbc.ProgrammingError, match=match):
        cursor.executemany("insert into t1 values (?)", [(value,)])


@pytest.mark.parametrize("fast", [False, True])
def test_decimal_scale_too_large(cursor: pyodbc.Cursor, fast):
    "A scale too large to bind raises instead of being truncated to a SQLSMALLINT"
    cursor.execute("create table t1(v decimal(18, 2))")
    cursor.fast_executemany = fast
    with pytest.raises(pyodbc.ProgrammingError, match="digits after the decimal point"):
        cursor.executemany("insert into t1 values (?)", [(Decimal("1E-40000"),)])


class _BadUUID(uuid.UUID):
    "A UUID whose bytes_le is the wrong length"
    @property
    def bytes_le(self):
        return b"short"


def test_uuid_subclass_bad_bytes_le(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(v uniqueidentifier)")
    with pytest.raises(TypeError, match="bytes_le"):
        cursor.execute("insert into t1 values (?)", _BadUUID(int=1))


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("length", [10, 4000, 100000])
def test_bytearray_params(cursor: pyodbc.Cursor, fast, length):
    "bytearray parameters are copied when bound and inserted correctly, long or short"
    cursor.execute("create table t1(n int, v varbinary(max))")
    cursor.fast_executemany = fast
    values = [bytearray(range(256)) * (length // 256) + bytearray(b"x" * (length % 256)),
              bytearray(b"y" * length)]
    cursor.executemany("insert into t1 values (?, ?)", list(enumerate(values)))
    rows = cursor.execute("select v from t1 order by n").fetchall()
    assert [row.v for row in rows] == [bytes(v) for v in values]


@pytest.mark.parametrize("length", [40, 4000])
def test_bytes_param_released_by_caller(cursor: pyodbc.Cursor, length):
    "A bytes parameter is kept alive until execution if the caller's list releases it"
    value = bytes(range(256)) * (length // 256) + b"x" * (length % 256)
    params = [bytes(bytearray(value)), None]

    class _ReleasingDecimal(Decimal):
        "Removes the bytes from the list when it is bound, after them"
        def as_tuple(self):
            params[0] = None
            junk = [b"\xaa" * length for _ in range(20)]  # reuse the freed memory
            del junk
            return super().as_tuple()

    params[1] = _ReleasingDecimal("1")
    row = cursor.execute("select ?, ?", params).fetchone()
    assert row[0] == value


@pytest.fixture
def tvp_decimal_proc(cursor: pyodbc.Cursor) -> Iterator[str]:
    """A procedure taking a one-decimal-column TVP and returning its rows."""
    cursor.execute("drop procedure if exists tvp_decimal_p")
    cursor.execute("drop type if exists tvp_decimal_t")
    cursor.execute("create type tvp_decimal_t as table (v decimal(20, 4))")
    cursor.execute("create procedure tvp_decimal_p @t tvp_decimal_t readonly"
                   " as select v from @t")
    cursor.commit()
    yield "{call tvp_decimal_p(?)}"
    cursor.execute("drop procedure if exists tvp_decimal_p")
    cursor.execute("drop type if exists tvp_decimal_t")
    cursor.commit()


class _RaisingDecimal(Decimal):
    "A Decimal whose as_tuple() raises"
    def as_tuple(self):
        raise ValueError("as_tuple failed")


@pytest.mark.skipif(SQLSERVER_YEAR < 2008, reason="TVP not supported until 2008")
@pytest.mark.skipif(IS_FREETDS, reason="FreeTDS does not support TVP")
def test_tvp_decimal_column_errors(cursor: pyodbc.Cursor, tvp_decimal_proc: str):
    "Errors from a later row of a Decimal TVP column are raised, not replaced"
    rows = [(Decimal("1.5"),), (Decimal("2.25"),)]
    results = [r.v for r in cursor.execute(tvp_decimal_proc, (rows,))]
    assert results == [Decimal("1.5000"), Decimal("2.2500")]
    with pytest.raises(TypeError, match="Expected Decimal"):
        cursor.execute(tvp_decimal_proc, ([(Decimal("1.5"),), (5,)],))
    with pytest.raises(ValueError, match="as_tuple failed"):
        cursor.execute(tvp_decimal_proc, ([(Decimal("1.5"),), (_RaisingDecimal("2"),)],))
    with pytest.raises(TypeError, match="invalid sign"):
        cursor.execute(tvp_decimal_proc,
                       ([(Decimal("1.5"),), (_BadTupleDecimal("2", (-5, (2,), 0)),)],))


def _decimal_samples(precision: int, scale: int) -> list[str]:
    "Random values that fit decimal(precision, scale), plus zero and the extremes"
    rnd = random.Random(precision * 100 + scale)
    values = ['0', '9' * (precision - scale) + ('.' + '9' * scale if scale else '')
              if precision > scale else '0.' + '9' * scale]
    for _ in range(50):
        digits = ''.join(rnd.choice('0123456789') for _ in range(rnd.randint(1, precision)))
        whole = digits[:max(0, len(digits) - scale)] or '0'
        frac = digits[max(0, len(digits) - scale):].rjust(scale, '0') if scale else ''
        values.append(rnd.choice(['', '-']) + whole + ('.' + frac if scale else ''))
    return values


DECIMAL_SHAPES = [(38, 0), (38, 10), (38, 38), (18, 2), (10, 9), (5, 0), (1, 0), (1, 1)]


@pytest.mark.parametrize("precision, scale", DECIMAL_SHAPES)
def test_decimal_binary_and_text_identical(cursor: pyodbc.Cursor, precision, scale):
    "Binary and text reads give identical Decimals, including the exponent"
    values = _decimal_samples(precision, scale)
    rows = ', '.join(f"({i}, cast('{s}' as decimal({precision}, {scale})))"
                     for i, s in enumerate(values))
    sql = f"select v from (values {rows}) t(n, v) order by n"
    results = {}
    for mode in ('binary', 'text'):
        cursor.connection.decimal_mode = mode
        results[mode] = [row[0] for row in cursor.execute(sql)]
    assert [d.as_tuple() for d in results['binary']] == [d.as_tuple() for d in results['text']]
    assert results['text'] == [Decimal(s) for s in values]
