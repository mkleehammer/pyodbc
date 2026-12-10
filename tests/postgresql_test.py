"""
Unit tests for PostgreSQL
"""
# -*- coding: utf-8 -*-

import ctypes
import os, random, sys, uuid
from decimal import Decimal
from typing import Iterator

import pyodbc, pytest


CNXNSTR = os.environ.get('PYODBC_POSTGRESQL', 'DSN=pyodbc-postgres')


def connect(autocommit=False, attrs_before=None):
    return pyodbc.connect(CNXNSTR, autocommit=autocommit, attrs_before=attrs_before)


@pytest.fixture()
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


def _generate_str(length, encoding=None):
    """
    Returns either a string or bytes, depending on whether encoding is provided,
    that is `length` elements long.

    If length is None, None is returned.  This simplifies the tests by letting us put None into
    an array of other lengths and pass them here, moving the special case check into one place.
    """
    if length is None:
        return None

    seed = '0123456789-abcdefghijklmnopqrstuvwxyz-'

    if length <= len(seed):
        v = seed
    else:
        c = (length + len(seed) - 1 // len(seed))
        v = seed * c

    v = v[:length]
    if encoding:
        v = v.encode(encoding)

    return v


def test_text(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col text)")
    assert cursor.connection.readvar_initsize == 4096

    # Two different read code paths exist based on the length.  Using 100 and 4000 will ensure
    # both are tested.
    for initsize in [None, 1024 * 1024, 0]:
        if initsize is not None:
            cursor.connection.readvar_initsize = initsize
        for length in [None, 0, 100, 1000, 4000]:
            cursor.execute("truncate table t1")
            param = _generate_str(length)
            cursor.execute("insert into t1 values (?)", param)
            result = cursor.execute("select col from t1").fetchval()
            assert result == param


def test_text_many(cursor: pyodbc.Cursor):

    # This shouldn't make a difference, but we'll ensure we can read and write from multiple
    # columns at the same time.

    cursor.execute("create table t1(col1 text, col2 text, col3 text)")

    v1 = 'ABCDEFGHIJ' * 30
    v2 = '0123456789' * 30
    v3 = '9876543210' * 30

    cursor.execute("insert into t1(col1, col2, col3) values (?,?,?)", v1, v2, v3)
    row = cursor.execute("select col1, col2, col3 from t1").fetchone()

    assert v1 == row.col1
    assert v2 == row.col2
    assert v3 == row.col3


def test_chinese(cursor: pyodbc.Cursor):
    v = '我的'
    row = cursor.execute("SELECT N'我的' AS name").fetchone()
    assert row[0] == v

    rows = cursor.execute("SELECT N'我的' AS name").fetchall()
    assert rows[0][0] == v


def test_bytea(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col bytea)")

    for length in [None, 0, 100, 1000, 4000]:
        cursor.execute("truncate table t1")
        param = _generate_str(length, 'utf8')
        cursor.execute("insert into t1 values (?)", param)
        result = cursor.execute("select col from t1").fetchval()
        assert result == param


def test_bytearray(cursor: pyodbc.Cursor):
    """
    We will accept a bytearray and treat it like bytes, but when reading we'll still
    get bytes back.
    """
    cursor.execute("create table t1(col bytea)")

    # Two different read code paths exist based on the length.  Using 100 and 4000 will ensure
    # both are tested.
    for length in [0, 100, 1000, 4000]:
        cursor.execute("truncate table t1")
        bytes = _generate_str(length, 'utf8')
        param = bytearray(bytes)
        cursor.execute("insert into t1 values (?)", param)
        result = cursor.execute("select col from t1").fetchval()
        assert result == bytes


def test_int(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col int)")
    for param in [None, -1, 0, 1, 0x7FFFFFFF]:
        cursor.execute("truncate table t1")
        cursor.execute("insert into t1 values (?)", param)
        result = cursor.execute("select col from t1").fetchval()
        assert result == param


def test_bigint(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col bigint)")
    for param in [None, -1, 0, 1, 0x7FFFFFFF, 0xFFFFFFFF, 0x123456789]:
        cursor.execute("truncate table t1")
        cursor.execute("insert into t1 values (?)", param)
        result = cursor.execute("select col from t1").fetchval()
        assert result == param


def test_float(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col float)")
    for param in [None, -1, 0, 1, -200, 20000]:
        cursor.execute("truncate table t1")
        cursor.execute("insert into t1 values (?)", param)
        result = cursor.execute("select col from t1").fetchval()
        assert result == param


def test_decimal(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col decimal(20,6))")

    # Note: Use strings to initialize the decimals to eliminate floating point rounding.
    #
    # Also, the ODBC docs show the value 100010 in the C struct, so I've included it here,
    # along with a couple of shifted versions.
    params = [Decimal(n) for n in "-1000.10 -1234.56 -1 0 1 1000.10 1234.56 100010 123456789.21".split()]
    params.append(None)

    for mode in ('binary', 'text', 'locale'):
        cursor.connection.decimal_mode = mode
        for param in params:
            cursor.execute("truncate table t1")
            cursor.execute("insert into t1 values (?)", param)
            result = cursor.execute("select col from t1").fetchval()
            assert result == param


def test_numeric(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(col numeric(20,6))")

    # Note: Use strings to initialize the decimals to eliminate floating point rounding.
    params = [Decimal(n) for n in "-1234.56  -1  0  1  1234.56  123456789.21".split()]
    params.append(None)

    for mode in ('binary', 'text', 'locale'):
        cursor.connection.decimal_mode = mode
        for param in params:
            cursor.execute("truncate table t1")
            cursor.execute("insert into t1 values (?)", param)
            result = cursor.execute("select col from t1").fetchval()
            assert result == param


def test_maxwrite(cursor: pyodbc.Cursor):
    # If we write more than `maxwrite` bytes, pyodbc will switch from binding the data all at
    # once to providing it at execute time with SQLPutData.  The default maxwrite is 1GB so
    # this is rarely needed in PostgreSQL but I need to test the functionality somewhere.
    cursor.connection.maxwrite = 300

    cursor.execute("create table t1(col text)")
    param = _generate_str(400)
    cursor.execute("insert into t1 values (?)", param)
    result = cursor.execute("select col from t1").fetchval()
    assert result == param


def test_nonnative_uuid(cursor: pyodbc.Cursor):
    pyodbc.native_uuid = False

    param = uuid.uuid4()
    cursor.execute("create table t1(n uuid)")
    cursor.execute("insert into t1 values (?)", param)

    result = cursor.execute("select n from t1").fetchval()
    assert isinstance(result, str)
    assert result == str(param).upper()


def test_native_uuid(cursor: pyodbc.Cursor):
    pyodbc.native_uuid = True
    # When true, we should return a uuid.UUID object.

    param = uuid.uuid4()
    cursor.execute("create table t1(n uuid)")
    cursor.execute("insert into t1 values (?)", param)

    result = cursor.execute("select n from t1").fetchval()
    assert isinstance(result, uuid.UUID)
    assert param == result


def test_close_cnxn(cursor: pyodbc.Cursor):
    """Make sure using a Cursor after closing its connection doesn't crash."""

    cursor.execute("create table t1(id integer, s varchar(20))")
    cursor.execute("insert into t1 values (?,?)", 1, 'test')
    cursor.execute("select * from t1")

    cursor.connection.close()

    # Now that the connection is closed, we expect an exception.  (If the code attempts to use
    # the HSTMT, we'll get an access violation instead.)

    with pytest.raises(pyodbc.ProgrammingError):
        cursor.execute("select * from t1")


def test_version():
    assert len(pyodbc.version.split('.')) == 3


def test_rowcount(cursor: pyodbc.Cursor):
    assert cursor.rowcount == -1
    # The spec says it should be -1 when not in use.

    cursor.execute("create table t1(col int)")
    count = 4
    for i in range(count):
        cursor.execute("insert into t1 values (?)", i)

    cursor.execute("select * from t1")
    assert cursor.rowcount == count

    cursor.execute("update t1 set col=col+1")
    assert cursor.rowcount == count

    cursor.execute("delete from t1")
    assert cursor.rowcount == count

    # This is a different code path - the value internally is SQL_NO_DATA instead of an empty
    # result set.  Just make sure it doesn't crash.
    cursor.execute("delete from t1")
    assert cursor.rowcount == 0

    # IMPORTANT: The ODBC spec says it should be -1 after the create table, but the PostgreSQL
    # driver is telling pyodbc the rowcount is 0.  Since we have no way of knowing when to
    # override it, we'll just update the test to ensure it is consistently zero.

    cursor.execute("create table t2(i int)")
    assert cursor.rowcount == 0


def test_row_description(cursor: pyodbc.Cursor):
    """
    Ensure Cursor.description is accessible as Row.cursor_description.
    """
    cursor.execute("create table t1(col1 int, col2 char(3))")
    cursor.execute("insert into t1 values(1, 'abc')")

    row = cursor.execute("select col1, col2 from t1").fetchone()

    assert row.cursor_description == cursor.description


def test_lower_case(cursor: pyodbc.Cursor):
    "Ensure pyodbc.lowercase forces returned column names to lowercase."

    try:
        pyodbc.lowercase = True

        cursor.execute("create table t1(Abc int, dEf int)")
        cursor.execute("select * from t1")

        names = {t[0] for t in cursor.description}
        assert names == {'abc', 'def'}
    finally:
        pyodbc.lowercase = False


def test_executemany(cursor: pyodbc.Cursor):

    cursor.execute("create table t1(col1 int, col2 varchar(10))")
    params = [(i, str(i)) for i in range(1, 6)]

    # Without fast_executemany

    cursor.executemany("insert into t1(col1, col2) values (?,?)", params)
    cursor.execute("select col1, col2 from t1 order by col1")
    results = [tuple(row) for row in cursor]
    assert results == params

    # With fast_executemany

    try:
        pyodbc.fast_executemany = True
        cursor.execute("truncate table t1")
        cursor.executemany("insert into t1(col1, col2) values (?,?)", params)
        cursor.execute("select col1, col2 from t1 order by col1")
        results = [tuple(row) for row in cursor]
        assert results == params
    finally:
        pyodbc.fast_executemany = False


def test_executemany_failure(cursor: pyodbc.Cursor):
    """
    Ensure that an exception is raised if one query in an executemany fails.
    """
    cursor.execute("create table t1(a int, b varchar(10))")

    params = [ (1, 'good'),
               ('error', 'not an int'),
               (3, 'good') ]

    with pytest.raises(pyodbc.Error):
        cursor.executemany("insert into t1(a, b) value (?, ?)", params)


def test_row_slicing(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(a int, b int, c int, d int)")
    cursor.execute("insert into t1 values(1,2,3,4)")

    row = cursor.execute("select * from t1").fetchone()

    result = row[:]
    assert result is row  # returned as is

    result = row[:-1]
    assert result == (1, 2, 3)  # returned as tuple

    result = row[0:4]
    assert result is row


def test_drivers():
    p = pyodbc.drivers()
    assert isinstance(p, list)


def test_datasources():
    p = pyodbc.dataSources()
    assert isinstance(p, dict)


def test_getinfo_string(cursor: pyodbc.Cursor):
    value = cursor.connection.getinfo(pyodbc.SQL_CATALOG_NAME_SEPARATOR)
    assert isinstance(value, str)


def test_getinfo_bool(cursor: pyodbc.Cursor):
    value = cursor.connection.getinfo(pyodbc.SQL_ACCESSIBLE_TABLES)
    assert isinstance(value, bool)


def test_getinfo_int(cursor: pyodbc.Cursor):
    value = cursor.connection.getinfo(pyodbc.SQL_DEFAULT_TXN_ISOLATION)
    assert isinstance(value, int)


def test_getinfo_smallint(cursor: pyodbc.Cursor):
    value = cursor.connection.getinfo(pyodbc.SQL_CONCAT_NULL_BEHAVIOR)
    assert isinstance(value, int)

def test_cnxn_execute_error(cursor: pyodbc.Cursor):
    """
    Make sure that Connection.execute (not Cursor) errors are not "eaten".

    GitHub issue #74
    """
    cursor.execute("create table t1(a int primary key)")
    cursor.execute("insert into t1 values (1)")
    with pytest.raises(pyodbc.Error):
        cursor.connection.execute("insert into t1 values (1)")

def test_row_repr(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(a int, b int, c int, d int)")
    cursor.execute("insert into t1 values(1,2,3,4)")

    row = cursor.execute("select * from t1").fetchone()

    result = str(row)
    assert result == "(1, 2, 3, 4)"

    result = str(row[:-1])
    assert result == "(1, 2, 3)"

    result = str(row[:1])
    assert result == "(1,)"


def test_autocommit(cursor: pyodbc.Cursor):
    assert cursor.connection.autocommit is False
    othercnxn = connect(autocommit=True)
    assert othercnxn.autocommit is True
    othercnxn.autocommit = False
    assert othercnxn.autocommit is False

def test_exc_integrity(cursor: pyodbc.Cursor):
    "Make sure an IntegretyError is raised"
    # This is really making sure we are properly encoding and comparing the SQLSTATEs.
    cursor.execute("create table t1(s1 varchar(10) primary key)")
    cursor.execute("insert into t1 values ('one')")
    with pytest.raises(pyodbc.IntegrityError):
        cursor.execute("insert into t1 values ('one')")


def test_cnxn_set_attr_before():
    # I don't have a getattr right now since I don't have a table telling me what kind of
    # value to expect.  For now just make sure it doesn't crash.
    # From the unixODBC sqlext.h header file.
    SQL_ATTR_PACKET_SIZE = 112
    _cnxn = connect(attrs_before={ SQL_ATTR_PACKET_SIZE : 1024 * 32 })


def test_cnxn_set_attr(cursor: pyodbc.Cursor):
    # I don't have a getattr right now since I don't have a table telling me what kind of
    # value to expect.  For now just make sure it doesn't crash.
    # From the unixODBC sqlext.h header file.
    SQL_ATTR_ACCESS_MODE = 101
    SQL_MODE_READ_ONLY   = 1
    cursor.connection.set_attr(SQL_ATTR_ACCESS_MODE, SQL_MODE_READ_ONLY)


def test_columns(cursor: pyodbc.Cursor):
    driver_version = tuple(
        int(x) for x in cursor.connection.getinfo(pyodbc.SQL_DRIVER_VER).split(".")
    )

    def _get_column_size(row):
        # the driver changed the name of the returned columns in version 13.02.
        # see https://odbc.postgresql.org/docs/release.html, release 13.02.0000, change 6.
        return row.column_size if driver_version >= (13, 2, 0) else row.precision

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
    assert row.type_name == 'int4', row.type_name
    row = results['b']
    assert row.type_name == 'varchar'
    assert _get_column_size(row) == 3, _get_column_size(row)
    row = results['xΏz']
    assert row.type_name == 'varchar'
    assert _get_column_size(row) == 4, _get_column_size(row)

    # Now do the same, but specifically pass in None to one of the keywords.  Old versions
    # were parsing arguments incorrectly and would raise an error.  (This crops up when
    # calling indirectly like columns(*args, **kwargs) which aiodbc does.)

    cursor.columns('t1', schema=None, catalog=None)
    results = {row.column_name: row for row in cursor}
    row = results['a']
    assert row.type_name == 'int4', row.type_name
    row = results['b']
    assert row.type_name == 'varchar'
    assert _get_column_size(row) == 3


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


def test_cancel(cursor: pyodbc.Cursor):
    # I'm not sure how to reliably cause a hang to cancel, so for now we'll settle with
    # making sure SQLCancel is called correctly.
    cursor.execute("select 1")
    cursor.cancel()

def test_emoticons_as_parameter(cursor: pyodbc.Cursor):
    # https://github.com/mkleehammer/pyodbc/issues/423
    #
    # When sending a varchar parameter, pyodbc is supposed to set ColumnSize to the number
    # of characters.  Ensure it works even with 4-byte characters.
    #
    # http://www.fileformat.info/info/unicode/char/1f31c/index.htm

    v = "x \U0001F31C z"

    cursor.execute("CREATE TABLE t1(s varchar(100))")
    cursor.execute("insert into t1 values (?)", v)

    result = cursor.execute("select s from t1").fetchone()[0]

    assert result == v

def test_emoticons_as_literal(cursor: pyodbc.Cursor):
    # https://github.com/mkleehammer/pyodbc/issues/630

    v = "x \U0001F31C z"

    cursor.execute("CREATE TABLE t1(s varchar(100))")
    cursor.execute(f"insert into t1 values ('{v}')")

    result = cursor.execute("select s from t1").fetchone()[0]

    assert result == v


def test_cursor_messages(cursor: pyodbc.Cursor):
    """
    Test the Cursor.messages attribute.
    """
    # Using INFO message level because they are always sent to the client regardless of

    # client_min_messages: https://www.postgresql.org/docs/11/runtime-config-client.html
    for msg in ('hello world', 'ABCDEFGHIJ' * 800):
        cursor.execute(f"""
            CREATE OR REPLACE PROCEDURE test_cursor_messages()
            LANGUAGE plpgsql
            AS $$
            BEGIN
                RAISE INFO '{msg}' USING ERRCODE = '01000';
            END;
            $$;
        """)
        cursor.execute("CALL test_cursor_messages();")
        messages = cursor.messages

        # There is a maximum size for these so the second msg will actually generate a bunch of
        # messages.  To make it easier to compare, we'll stitch them back together.

        if len(messages) > 1:
            concat = ''.join(t[1] for t in messages)
            messages = [(messages[0][0], concat)]

        assert messages == [('[01000] (-1)', f'INFO: {msg}')]


def test_output_conversion(cursor: pyodbc.Cursor):
    # Note the use of SQL_WVARCHAR, not SQL_VARCHAR.

    def convert(value):
        # The value is the raw bytes (as a bytes object) read from the
        # database.  We'll simply add an X at the beginning at the end.
        return 'X' + value.decode('latin1') + 'X'

    cursor.execute("create table t1(n int, v varchar(10))")
    cursor.execute("insert into t1 values (1, '123.45')")

    cursor.connection.add_output_converter(pyodbc.SQL_WVARCHAR, convert)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'

    # Clear all conversions and try again.  There should be no Xs this time.
    cursor.connection.clear_output_converters()
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'

    # Same but clear using remove_output_converter.
    cursor.connection.add_output_converter(pyodbc.SQL_WVARCHAR, convert)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'

    cursor.connection.remove_output_converter(pyodbc.SQL_WVARCHAR)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'

    # And lastly, clear by passing None for the converter.
    cursor.connection.add_output_converter(pyodbc.SQL_WVARCHAR, convert)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == 'X123.45X'

    cursor.connection.add_output_converter(pyodbc.SQL_WVARCHAR, None)
    value = cursor.execute("select v from t1").fetchone()[0]
    assert value == '123.45'


def test_refcount_encoding():
    """
    Ensure we handle the reference count to `encoding` properly.  In the past we freed a
    borrowed reference.  This would cause a segfault.
    """
    # https://github.com/mkleehammer/pyodbc/issues/1343
    import sys
    encoding = 'utf-16le'
    count_before = sys.getrefcount(encoding)

    def _test():
        # I've moved this into a function so the exception's stack trace will be freed under
        # the covers when we leave the function.  Otherwise we'd have a 2nd reference to
        # `encoding` in the stack trace of the exception.
        try:
            cnxn = pyodbc.connect(CNXNSTR, encoding=encoding)
        except:
            pass

    for i in range(10):
        _test()

    count_after = sys.getrefcount(encoding)

    assert count_after == count_before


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


# ---------------------------------------------------------------------------------------------
# DECIMAL / NUMERIC reads and writes that 5.4.0 gets wrong.
#
# psqlODBC cannot put NaN, Infinity, or more than 38 digits into a SQL_NUMERIC_STRUCT, and
# formats numeric text using the process's C locale at fetch time.
# ---------------------------------------------------------------------------------------------

SPECIAL_VALUES = ['NaN', 'Infinity', '-Infinity']

# More digits than a SQL_NUMERIC_STRUCT can hold.
BIG_NUMERICS = [
    '123456789012345678901234567890123456789012345',
    '-123456789012345678901234567890123456789012345',
    '1234567890123456789012345678901234567890.5',
]

# How each decimal test reads DECIMAL/NUMERIC columns: the connection's default, forced text,
# or forced binary (SQL_NUMERIC_STRUCT).
DECIMAL_MODES = ['default', 'text', 'binary']


def _set_decimal_mode(cnxn, mode):
    if mode != 'default':
        cnxn.decimal_mode = mode


def _skip_without_numeric_infinity(cursor, value):
    # PostgreSQL added Infinity to numeric in version 14.
    version = int(cursor.execute('show server_version_num').fetchval())
    if 'Infinity' in value and version < 140000:
        pytest.skip('numeric Infinity requires PostgreSQL 14')


@pytest.fixture()
def comma_locale():
    """
    Sets LC_NUMERIC to a locale whose decimal point is a comma, *after* pyodbc was imported, so
    psqlODBC formats numerics as '3656,88' while pyodbc's decimal separator is still '.'.
    """
    import locale
    saved = locale.setlocale(locale.LC_NUMERIC)
    for name in ('de_DE.UTF-8', 'de_DE.utf8', 'German_Germany.1252'):
        try:
            locale.setlocale(locale.LC_NUMERIC, name)
            break
        except locale.Error:
            pass
    else:
        pytest.skip('no comma-decimal locale is installed')
    try:
        yield
    finally:
        locale.setlocale(locale.LC_NUMERIC, saved)


def test_decimal_mode_default(cursor: pyodbc.Cursor):
    # psqlODBC cannot put NaN, Infinity, or more than 38 digits in a SQL_NUMERIC_STRUCT.
    assert cursor.connection.decimal_mode == 'text'


@pytest.mark.parametrize('mode', ['default', 'text'])
@pytest.mark.parametrize('value', SPECIAL_VALUES)
def test_numeric_special_values_read(cursor: pyodbc.Cursor, mode, value):
    # 5.4.0 reads these as Decimal('0') in binary mode and raises InvalidOperation in text
    # mode.
    _skip_without_numeric_infinity(cursor, value)
    _set_decimal_mode(cursor.connection, mode)
    cursor.execute("create table t1(col numeric)")
    cursor.execute(f"insert into t1 values ('{value}')")
    result = cursor.execute("select col from t1").fetchval()
    assert str(result) == value


@pytest.mark.parametrize('mode', DECIMAL_MODES)
@pytest.mark.parametrize('value', BIG_NUMERICS)
def test_numeric_over_38_digits_read(cursor: pyodbc.Cursor, mode, value):
    # psqlODBC overflows the struct and returns SQL_SUCCESS_WITH_INFO (01004); 5.4.0 ignores
    # the info and returns a wrong number.  The binary path raises rather than reading the
    # column again as text.
    _set_decimal_mode(cursor.connection, mode)
    # Both an unconstrained column and one whose declared precision is over 38.
    cursor.execute("create table t1(col numeric, col50 numeric(50,1))")
    cursor.execute(f"insert into t1 values ({value}, {value})")
    for col in ['col', 'col50']:
        cursor.execute(f"select {col} from t1")
        if mode == 'binary':
            with pytest.raises(pyodbc.DataError, match='does not fit'):
                cursor.fetchval()
        else:
            assert cursor.fetchval() == Decimal(value)


@pytest.mark.parametrize('mode', DECIMAL_MODES)
def test_numeric_read_comma_locale(cursor: pyodbc.Cursor, comma_locale, mode):
    # With a comma-decimal locale set after import, 5.4.0's text path strips the comma and
    # reads 3656,88 as 365688.
    _set_decimal_mode(cursor.connection, mode)
    values = ['3656.88', '-3656.88', '0.5', '-0.5', '1234567', '0']
    cursor.execute("create table t1(n int, col numeric(20,2))")
    for i, v in enumerate(values):
        cursor.execute(f"insert into t1 values ({i}, {v})")
    results = [row.col for row in cursor.execute("select col from t1 order by n")]
    assert results == [Decimal(v) for v in values]


def test_numeric_read_comma_locale_nan(cursor: pyodbc.Cursor, comma_locale):
    # The locale must not break the special values.
    cursor.execute("create table t1(col numeric)")
    cursor.execute("insert into t1 values ('NaN')")
    assert cursor.execute("select col from t1").fetchval().is_nan()


def test_numeric_write_comma_locale(cursor: pyodbc.Cursor, comma_locale):
    # Writes are not affected by the locale; this guards against a fix that changes that.
    cursor.execute("create table t1(col numeric(20,2))")
    cursor.execute("insert into t1 values (?)", Decimal('3656.88'))
    # A separate cursor, to stay clear of test_fast_executemany_decimal_scale_after_reuse.
    fast = cursor.connection.cursor()
    fast.fast_executemany = True
    fast.executemany("insert into t1 values (?)", [(Decimal('-1234.5'),)])
    results = [row[0] for row in cursor.execute("select col::text from t1 order by 1")]
    assert results == ['-1234.50', '3656.88']


@pytest.mark.parametrize('mode', ['default', 'text'])
def test_numeric_read_separator_mismatch(cursor: pyodbc.Cursor, mode):
    # The driver sends '3656.88' but pyodbc's separator is ',' (the shape of #753), so 5.4.0's
    # text path strips the '.' and reads 365688.
    _set_decimal_mode(cursor.connection, mode)
    saved = pyodbc.getDecimalSeparator()
    pyodbc.setDecimalSeparator(',')
    try:
        result = cursor.execute("select 3656.88::numeric(10,2)").fetchval()
    finally:
        pyodbc.setDecimalSeparator(saved)
    assert result == Decimal('3656.88')


@pytest.mark.parametrize('value', SPECIAL_VALUES)
def test_numeric_special_values_write(cursor: pyodbc.Cursor, value):
    # 5.4.0 raises SystemError after inserting 0.
    _skip_without_numeric_infinity(cursor, value)
    cursor.execute("create table t1(col numeric)")
    cursor.execute("insert into t1 values (?)", Decimal(value))
    assert cursor.execute("select col::text from t1").fetchval() == value


def test_numeric_snan_write_rejected(cursor: pyodbc.Cursor):
    # No database stores a signaling NaN.
    cursor.execute("create table t1(col numeric)")
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.execute("insert into t1 values (?)", Decimal('sNaN'))


@pytest.mark.parametrize('value', SPECIAL_VALUES)
def test_numeric_special_values_fast_executemany_rejected(cursor: pyodbc.Cursor, value):
    # A SQL_NUMERIC_STRUCT cannot hold these, so fast_executemany raises instead of writing 0.
    cursor.execute("create table t1(col numeric)")
    cursor.fast_executemany = True
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.executemany("insert into t1 values (?)", [(Decimal(value),)])
    assert cursor.execute("select count(*) from t1").fetchval() == 0


@pytest.mark.parametrize('first', ['execute', 'fast_executemany'])
def test_fast_executemany_decimal_scale_after_reuse(cursor: pyodbc.Cursor, first):
    # psqlODBC does not support SQLDescribeParam.  5.4.0 reuses the scale guessed from an
    # earlier statement on the same cursor and raises "Converting decimal loses precision".
    cursor.execute("create table t1(col numeric(10,2))")
    sql = "insert into t1 values (?)"
    if first == 'execute':
        cursor.execute(sql, Decimal('3656'))
    else:
        cursor.fast_executemany = True
        cursor.executemany(sql, [(Decimal('3656'),)])
    cursor.fast_executemany = True
    cursor.executemany(sql, [(Decimal('3656.88'),), (Decimal('-0.5'),)])
    results = [row[0] for row in cursor.execute("select col::text from t1 order by col")]
    assert results == ['-0.50', '3656.00', '3656.88']


def test_fast_executemany_decimal_scale_from_values(cursor: pyodbc.Cursor):
    # psqlODBC describes every numeric parameter as numeric(28,6), so 5.4.0 rejected any value
    # with more than 6 decimal places.  The scale now comes from the values, growing as rows
    # need it.
    cursor.execute("create table t1(n int, col numeric(30,12))")
    values = [None, '1', '0.1234567', '-2.5', '123456789012345678.123456789012', None, '7.1']
    cursor.fast_executemany = True
    cursor.executemany("insert into t1 values (?, ?)",
                       [(i, None if v is None else Decimal(v)) for i, v in enumerate(values)])
    results = [row[0] for row in cursor.execute("select col from t1 order by n")]
    assert results == [None if v is None else Decimal(v) for v in values]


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
    rows = ', '.join(f"({i}, '{s}')" for i, s in enumerate(values))
    sql = f"select v::numeric({precision}, {scale}) from (values {rows}) t(n, v) order by n"
    results = {}
    for mode in ('binary', 'text'):
        cursor.connection.decimal_mode = mode
        results[mode] = [row[0] for row in cursor.execute(sql)]
    assert [d.as_tuple() for d in results['binary']] == [d.as_tuple() for d in results['text']]
    assert results['text'] == [Decimal(s) for s in values]


def _fast_executemany_numeric(cursor: pyodbc.Cursor, values, column="numeric"):
    "Inserts values with fast_executemany and returns them read back in order"
    cursor.execute(f"create table t1(n int, v {column})")
    cursor.fast_executemany = True
    cursor.executemany("insert into t1 values (?, ?)", list(enumerate(values)))
    return [row[0] for row in cursor.execute("select v from t1 order by n")]


@pytest.mark.parametrize("values", [
    pytest.param(['1E-30', '123456789'], id="int-digits-after-scale"),
    pytest.param(['1E-38', '3'], id="whole-after-scale-38"),
    pytest.param(['0.333333333333333333333333333333', '123456789012.5'], id="mixed"),
    pytest.param(['0E-50', '12'], id="zero-with-exponent"),
    pytest.param(['1.' + '0' * 40, '5.5'], id="trailing-zeros"),
    pytest.param(['0.123456789012345678901234567890', '12345678901'], id="shrink"),
    pytest.param([str(Decimal(1).scaleb(-(i % 39))) for i in range(80)], id="many-scales"),
])
def test_fast_executemany_guessed_scale_values(cursor: pyodbc.Cursor, values):
    """
    psqlODBC cannot describe parameters, so the scale comes from the values.  A row that does
    not fit the scale chosen for earlier rows rebinds instead of losing digits (5.5.0 betas
    stored 123456789 as 23456789) or failing.
    """
    values = [Decimal(v) for v in values]
    assert _fast_executemany_numeric(cursor, values) == values


def test_fast_executemany_guessed_scale_int_after_scale(cursor: pyodbc.Cursor):
    "A Python int after a guessed scale rebinds instead of losing its leading digit"
    values = [Decimal('1E-30'), 123456789, Decimal('2.5'), 10**37]
    assert _fast_executemany_numeric(cursor, values) == [Decimal(v) for v in values]


@pytest.mark.parametrize("before", [[], [Decimal('1E-30')]], ids=["alone", "after-scale"])
@pytest.mark.parametrize("value", [
    pytest.param(Decimal('12.1111111111111111111111111111111111111'), id="39-digits"),
    pytest.param(Decimal('1' * 39), id="39-digit-decimal"),
])
def test_fast_executemany_too_many_digits(cursor: pyodbc.Cursor, before, value):
    "A value with more than 38 digits raises instead of being stored with a digit missing"
    cursor.execute("create table t1(v numeric)")
    cursor.fast_executemany = True
    with pytest.raises(pyodbc.ProgrammingError, match="Numeric overflow|loses precision"):
        cursor.executemany("insert into t1 values (?)", [(v,) for v in before + [value]])


def test_fast_executemany_too_many_digits_int(cursor: pyodbc.Cursor):
    "A 39-digit int bound as a numeric raises instead of being stored with a digit missing"
    cursor.execute("create table t1(v numeric)")
    cursor.fast_executemany = True
    with pytest.raises(pyodbc.ProgrammingError, match="Numeric overflow"):
        cursor.executemany("insert into t1 values (?)", [(Decimal('1.5'),), (int('1' * 39),)])


def test_fast_executemany_guessed_scale_too_small(cursor: pyodbc.Cursor):
    "More than 38 decimal places cannot be bound"
    with pytest.raises(pyodbc.ProgrammingError, match="loses precision"):
        _fast_executemany_numeric(cursor, [Decimal('1E-40')])


@pytest.mark.parametrize("sizes", [[(pyodbc.SQL_DECIMAL, 18)], [18]])
def test_fast_executemany_setinputsizes_without_scale(cursor: pyodbc.Cursor, sizes):
    "setinputsizes without a scale still takes the scale from the values"
    cursor.execute("create table t1(v numeric(18, 9))")
    cursor.fast_executemany = True
    cursor.setinputsizes(sizes)
    values = [Decimal('1.1234567'), Decimal('12345.123456789')]
    cursor.executemany("insert into t1 values (?)", [(v,) for v in values])
    assert [row[0] for row in cursor.execute("select v from t1 order by v")] == values


def test_fast_executemany_decimal_and_str(cursor: pyodbc.Cursor):
    "A guessed Decimal scale does not change how a str in the same column is bound"
    values = ['x' * 60, Decimal('15'), 'y' * 60]
    results = _fast_executemany_numeric(cursor, values, column="text")
    assert results == ['x' * 60, '15', 'y' * 60]


def test_fetch_decimal_as_string_round_trip(cursor: pyodbc.Cursor):
    "Saving and restoring the deprecated attribute does not change the mode"
    cnxn = cursor.connection
    assert cnxn.decimal_mode == 'text'
    with pytest.warns(FutureWarning):
        saved = cnxn.fetch_decimal_as_string
    with pytest.warns(FutureWarning):
        cnxn.fetch_decimal_as_string = saved
    assert cnxn.decimal_mode == 'text'
    with pytest.warns(FutureWarning):
        cnxn.fetch_decimal_as_string = False
    assert cnxn.decimal_mode == 'binary'
    with pytest.warns(FutureWarning):
        cnxn.fetch_decimal_as_string = True
    assert cnxn.decimal_mode == 'locale'


def test_fast_executemany_parameter_uses_cursor(cursor: pyodbc.Cursor):
    "A parameter whose Python code calls back into its cursor raises instead of crashing"
    # It freed the parameter array ExecuteMulti was filling.
    class D(Decimal):
        def as_tuple(self):
            cursor.execute("select 1, 2, 3 where 1 = ? and 2 = ?", 1, 2)
            return super().as_tuple()

    cursor.execute("create table t1(a varchar(10), b numeric(10, 2), c varchar(10))")
    cursor.fast_executemany = True
    with pytest.raises(pyodbc.ProgrammingError, match="code it is running"):
        cursor.executemany("insert into t1 values (?, ?, ?)",
                           [('1', D('2'), '3'), ('4', D('5'), '6')])
    cursor.executemany("insert into t1 values (?, ?, ?)", [('1', Decimal('2'), '3')])
    assert cursor.execute("select b::text from t1").fetchval() == '2.00'


def test_fast_executemany_sequence_closes_cursor(cursor: pyodbc.Cursor):
    "fast_executemany raises when the parameter list's __len__ closes the cursor"
    cursor.execute("create table t1(a varchar(10))")
    # A second cursor, since the fixture's teardown uses the first.
    cursor = cursor.connection.cursor()

    class Rows(list):
        def __len__(self):
            cursor.close()
            return list.__len__(self)

    cursor.fast_executemany = True
    with pytest.raises(pyodbc.ProgrammingError, match="closed cursor"):
        cursor.executemany("insert into t1 values (?)", Rows([('x',)]))


def test_fast_executemany_parameter_clears_list(cursor: pyodbc.Cursor):
    "fast_executemany keeps the parameters even if Python code it runs clears their lists"
    # It read the rows and cells through the lists' item arrays, which clear() freed.
    rows = [['1', None, '3'], ['4', None, '6']]
    first = rows[0]

    class D(Decimal):
        def as_tuple(self):
            # The first row is being bound when this runs.
            first.clear()
            rows.clear()
            return super().as_tuple()

    rows[0][1] = D('2')
    rows[1][1] = D('5')
    cursor.execute("create table t1(a varchar(10), b numeric(10, 2), c varchar(10))")
    cursor.fast_executemany = True
    cursor.executemany("insert into t1 values (?, ?, ?)", rows)
    result = [tuple(r) for r in cursor.execute("select a, b::text, c from t1 order by a")]
    assert result == [('1', '2.00', '3'), ('4', '5.00', '6')]


def test_nextset_metadata_codec_uses_cursor(cursor: pyodbc.Cursor):
    "A Python codec decoding column names in nextset that calls back into its cursor raises"
    import codecs

    calls = []

    def decode(data, errors='strict'):
        calls.append(1)
        if len(calls) == 2:
            cursor.close()
        return codecs.utf_16_le_decode(bytes(data), errors)

    def encode(text, errors='strict'):
        return codecs.utf_16_le_encode(text, errors)

    def search(name):
        if name == 'pyodbc_test_reenter':
            return codecs.CodecInfo(encode, decode, name=name)
        return None

    codecs.register(search)
    try:
        cursor.execute("select 1 as a; select 2 as b, 3 as c, 4 as d")
        cursor.connection.setdecoding(pyodbc.SQL_WMETADATA, encoding='pyodbc_test_reenter',
                                      ctype=pyodbc.SQL_WCHAR)
        with pytest.raises(pyodbc.ProgrammingError, match="code it is running"):
            cursor.nextset()
    finally:
        codecs.unregister(search)


@pytest.mark.parametrize("width", [3, 25])
@pytest.mark.parametrize("kind", [tuple, list])
def test_fast_executemany_row_wrong_length(cursor: pyodbc.Cursor, kind, width):
    "A later row with the wrong number of parameters raises without dropping a reference"
    # The error path released the row twice, so the caller's row lost a reference each time
    # and was freed while still in use.
    cursor.execute("create table t1(a varchar(10), b varchar(10))")
    cursor.fast_executemany = True
    bad = kind(['x'] * width)
    before = sys.getrefcount(bad)
    for _ in range(5):
        with pytest.raises(pyodbc.ProgrammingError, match="Expected 2 parameters"):
            cursor.executemany("insert into t1 values (?, ?)", [kind(['a', 'b']), bad])
    assert sys.getrefcount(bad) == before
