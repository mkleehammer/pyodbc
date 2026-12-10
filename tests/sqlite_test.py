#!/usr/bin/python
"""
Unit tests for SQLite

Download the SQLite ODBC driver from http://www.ch-werner.de/sqliteodbc

To use, set the connection parameter in the PYODBC_SQLITE shell variable, e.g.:

Windows:
set PYODBC_SQLITE=driver={SQLite3 ODBC Driver};Database=:memory:;

Unix/Mac:
export PYODBC_SQLITE=driver={SQLite3};Database=/tmp/test.db;

Then run the unit tests with:
python -m pytest tests/sqlite_test.py
"""

import ctypes
import os
import pathlib
import pickle
import platform
import re
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, time

import pyodbc
import pytest


# the typical name of the SQLite driver on different platforms
DEFAULT_DRIVER = 'SQLite3 ODBC Driver' if platform.system() == 'Windows' else 'SQLite3'

_TESTSTR = '0123456789-abcdefghijklmnopqrstuvwxyz-'


def _generate_test_string(length):
    """
    Returns a string of `length` characters, constructed by repeating _TESTSTR as necessary.

    To enhance performance, there are 3 ways data is read, based on the length of the value, so most data types are
    tested with 3 lengths.  This function helps us generate the test data.

    We use a recognizable data set instead of a single character to make it less likely that "overlap" errors will
    be hidden and to help us manually identify where a break occurs.
    """
    if length <= len(_TESTSTR):
        return _TESTSTR[:length]

    c = (length + len(_TESTSTR) - 1) // len(_TESTSTR)
    v = _TESTSTR * c
    return v[:length]


SMALL_FENCEPOST_SIZES = [0, 1, 255, 256, 510, 511, 512, 1023, 1024, 2047, 2048, 4000]
LARGE_FENCEPOST_SIZES = [4095, 4096, 4097, 10 * 1024, 20 * 1024]

STR_FENCEPOSTS = [_generate_test_string(size) for size in SMALL_FENCEPOST_SIZES]
BYTE_FENCEPOSTS = [bytes(s, 'ascii') for s in STR_FENCEPOSTS]
IMAGE_FENCEPOSTS = BYTE_FENCEPOSTS + [bytes(_generate_test_string(size), 'ascii') for size in LARGE_FENCEPOST_SIZES]


@pytest.fixture
def connection_string(tmp_path: pathlib.Path):
    return os.environ.get('PYODBC_SQLITE', f'driver={DEFAULT_DRIVER};database={tmp_path}/test.db')


@pytest.fixture
def cnxn(connection_string: str):
    c = pyodbc.connect(connection_string, autocommit=False, attrs_before=None)
    yield c
    if not c.closed:
        c.close()


@pytest.fixture
def cursor(cnxn: pyodbc.Connection) -> Iterator[pyodbc.Cursor]:
    cur = cnxn.cursor()

    cur.execute("drop table if exists t0")
    cur.execute("drop table if exists t1")
    cur.execute("drop table if exists t2")
    cnxn.commit()

    return cur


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
    cursor.execute("insert into t2 values (?)", datetime.now())  # noqa: DTZ005


def test_fast_executemany_negative_scale(cursor: pyodbc.Cursor):
    "A negative decimal scale must not be used to index the scaling table"
    cursor.execute("create table t1(n numeric(18, 0))")
    cursor.fast_executemany = True
    cursor.setinputsizes([(pyodbc.SQL_DECIMAL, 18, -1)])
    with pytest.raises(pyodbc.ProgrammingError, match="Numeric overflow"):
        cursor.executemany("insert into t1 values (?)", [(123,)])


def test_drivers():
    p = pyodbc.drivers()
    assert isinstance(p, list)


def test_datasources():
    p = pyodbc.dataSources()
    assert isinstance(p, dict)


def test_connect_bad_encoding(connection_string: str):
    "An encoding name that can't be encoded raises instead of crashing"
    with pytest.raises(UnicodeEncodeError):
        pyodbc.connect(connection_string, encoding="\udcff",
                       attrs_before={pyodbc.SQL_ATTR_CURRENT_CATALOG: "x"})


def test_attrs_before_sequence_error(connection_string: str):
    "An error reading an attrs_before sequence value propagates"
    class BadSequence:
        def __len__(self):
            return 1

        def __getitem__(self, i):
            raise ValueError("no items")

    with pytest.raises(ValueError, match="no items"):
        pyodbc.connect(connection_string,
                       attrs_before={pyodbc.SQL_ATTR_CURRENT_CATALOG: BadSequence()})


@pytest.mark.parametrize('key', [2**31, -2**31 - 1, 2**40 + 102, 2**64])
def test_attrs_before_key_out_of_range(connection_string: str, key):
    "attrs_before keys that don't fit a SQLINTEGER raise instead of being truncated"
    # 2**40 + 102 was truncated to 102, SQL_ATTR_AUTOCOMMIT.
    with pytest.raises(OverflowError):
        pyodbc.connect(connection_string, attrs_before={key: 1})


def test_set_attr_errors(cnxn: pyodbc.Connection):
    "set_attr raises for values it can't pass and for a closed connection"
    with pytest.raises(UnicodeEncodeError):
        cnxn.set_attr(pyodbc.SQL_ATTR_CURRENT_CATALOG, "\ud800")
    with pytest.raises(OverflowError):
        cnxn.set_attr(pyodbc.SQL_ATTR_CURRENT_CATALOG, 2**100)
    cnxn.close()
    with pytest.raises(pyodbc.ProgrammingError, match="closed connection"):
        cnxn.set_attr(pyodbc.SQL_ATTR_CURRENT_CATALOG, "x")


def test_searchescape_closed(cnxn: pyodbc.Connection):
    cnxn.close()
    with pytest.raises(pyodbc.ProgrammingError, match="closed connection"):
        cnxn.searchescape


def test_timefromticks():
    "TimeFromTicks accepts floats and rejects timestamps localtime() can't represent"
    assert isinstance(pyodbc.TimeFromTicks(1.5), time)
    with pytest.raises(OverflowError):
        pyodbc.TimeFromTicks(2**62)
    with pytest.raises(OverflowError):
        pyodbc.TimeFromTicks(2**100)


def test_getinfo_string(cnxn: pyodbc.Connection):
    value = cnxn.getinfo(pyodbc.SQL_CATALOG_NAME_SEPARATOR)
    assert isinstance(value, str)


def test_getinfo_bool(cnxn: pyodbc.Connection):
    value = cnxn.getinfo(pyodbc.SQL_ACCESSIBLE_TABLES)
    assert isinstance(value, bool)


def test_getinfo_int(cnxn: pyodbc.Connection):
    value = cnxn.getinfo(pyodbc.SQL_DEFAULT_TXN_ISOLATION)
    assert isinstance(value, int)


def test_getinfo_smallint(cnxn: pyodbc.Connection):
    value = cnxn.getinfo(pyodbc.SQL_CONCAT_NULL_BEHAVIOR)
    assert isinstance(value, int)


def _test_strtype(cursor: pyodbc.Cursor, sqltype, value, colsize=None):
    """
    The implementation for string, Unicode, and binary tests.
    """
    assert colsize is None or (value is None or colsize >= len(value))
    assert cursor.connection.readvar_initsize == 4096

    for initsize in [None, 1024 * 1024, 0]:
        if initsize is not None:
            cursor.connection.readvar_initsize = initsize
        if colsize:
            sql = "create table t1(s {}({}))".format(sqltype, colsize)
        else:
            sql = "create table t1(s {})".format(sqltype)

        cursor.execute(sql)
        cursor.execute("insert into t1 values(?)", value)
        v = cursor.execute("select * from t1").fetchone()[0]
        assert type(v) is type(value)

        if value is not None:
            assert len(v) == len(value)

        assert v == value

        # Reported by Andy Hochhaus in the pyodbc group: In 2.1.7 and earlier, a hardcoded length of 255 was used to
        # determine whether a parameter was bound as a SQL_VARCHAR or SQL_LONGVARCHAR.  Apparently SQL Server chokes if
        # we bind as a SQL_LONGVARCHAR and the target column size is 8000 or less, which is considers just SQL_VARCHAR.
        # This means binding a 256 character value would cause problems if compared with a VARCHAR column under
        # 8001. We now use SQLGetTypeInfo to determine the time to switch.
        #
        # [42000] [Microsoft][SQL Server Native Client 10.0][SQL Server]The data types varchar and text are incompatible in the equal to operator.

        cursor.execute("select * from t1 where s=?", value)
        cursor.execute("drop table t1")


def _test_strliketype(cursor: pyodbc.Cursor, sqltype, value, colsize=None):
    """
    The implementation for text, image, ntext, and binary.

    These types do not support comparison operators.
    """
    assert colsize is None or (value is None or colsize >= len(value))

    if colsize:
        sql = "create table t1(s {}({}))".format(sqltype, colsize)
    else:
        sql = "create table t1(s {})".format(sqltype)

    cursor.execute(sql)
    cursor.execute("insert into t1 values(?)", value)
    v = cursor.execute("select * from t1").fetchone()[0]
    assert type(v) is type(value)

    if value is not None:
        assert len(v) == len(value)

    assert v == value


#
# text
#

def test_text_null(cursor: pyodbc.Cursor):
    _test_strtype(cursor, 'text', None, 100)


# Generate a test for each fencepost size: test_text_0, etc.
def _maketest(value):
    def t(cursor: pyodbc.Cursor):
        _test_strtype(cursor, 'text', value, len(value))
    return t

for value in STR_FENCEPOSTS:
    locals()['test_text_{}'.format(len(value))] = _maketest(value)


def test_text_upperlatin(cursor: pyodbc.Cursor):
    _test_strtype(cursor, 'varchar', 'á')


#
# blob
#

def test_null_blob(cursor: pyodbc.Cursor):
    _test_strtype(cursor, 'blob', None, 100)


def test_large_null_blob(cursor: pyodbc.Cursor):
    # Bug 1575064
    _test_strtype(cursor, 'blob', None, 4000)


# Generate a test for each fencepost size: test_unicode_0, etc.
def _maketest(value):
    def t(cursor: pyodbc.Cursor):
        _test_strtype(cursor, 'blob', value, len(value))
    return t

for value in BYTE_FENCEPOSTS:
    locals()['test_blob_{}'.format(len(value))] = _maketest(value)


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


def test_close_cnxn(cursor: pyodbc.Cursor, cnxn):
    """Make sure using a Cursor after closing its connection doesn't crash."""

    cursor.execute("create table t1(id integer, s varchar(20))")
    cursor.execute("insert into t1 values (?,?)", 1, 'test')
    cursor.execute("select * from t1")

    cnxn.close()

    # Now that the connection is closed, we expect an exception.  (If the code attempts to use
    # the HSTMT, we'll get an access violation instead.)
    sql = "select * from t1"
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.execute(sql)


def test_negative_row_index(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(s varchar(20))")
    cursor.execute("insert into t1 values(?)", "1")
    row = cursor.execute("select * from t1").fetchone()
    assert row[0] == "1"
    assert row[-1] == "1"


def test_version():
    assert len(pyodbc.version.split('.')) == 3  # 1.3.1 etc.


#
# ints and floats
#

def test_int(cursor: pyodbc.Cursor):
    value = 1234
    cursor.execute("create table t1(n int)")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select n from t1").fetchone()[0]
    assert result == value


def test_negative_int(cursor: pyodbc.Cursor):
    value = -1
    cursor.execute("create table t1(n int)")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select n from t1").fetchone()[0]
    assert result == value


def test_bigint(cursor: pyodbc.Cursor):
    value = 3000000000
    cursor.execute("create table t1(d bigint)")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select d from t1").fetchone()[0]
    assert result == value


def test_negative_bigint(cursor: pyodbc.Cursor):
    # Issue 186: BIGINT problem on 32-bit architecture
    value = -430000000
    cursor.execute("create table t1(d bigint)")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select d from t1").fetchone()[0]
    assert result == value


def test_float(cursor: pyodbc.Cursor):
    value = 1234.567
    cursor.execute("create table t1(n float)")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select n from t1").fetchone()[0]
    assert result == value


def test_negative_float(cursor: pyodbc.Cursor):
    value = -200
    cursor.execute("create table t1(n float)")
    cursor.execute("insert into t1 values (?)", value)
    result = cursor.execute("select n from t1").fetchone()[0]
    assert value == result


#
# rowcount
#

# Note: SQLRowCount does not define what the driver must return after a select statement
# and says that its value should not be relied upon.  The sqliteodbc driver is hardcoded to
# return 0 so I've deleted the test.

def test_rowcount_delete(cursor: pyodbc.Cursor):
    assert cursor.rowcount == 0
    cursor.execute("create table t1(i int)")
    count = 4
    for i in range(count):
        cursor.execute("insert into t1 values (?)", i)
    cursor.execute("delete from t1")
    assert cursor.rowcount == count


def test_rowcount_nodata(cursor: pyodbc.Cursor):
    """
    This represents a different code path than a delete that deleted something.

    The return value is SQL_NO_DATA and code after it was causing an error.  We could use SQL_NO_DATA to step over
    the code that errors out and drop down to the same SQLRowCount code.  On the other hand, we could hardcode a
    zero return value.
    """
    cursor.execute("create table t1(i int)")
    # This is a different code path internally.
    cursor.execute("delete from t1")
    assert cursor.rowcount == 0


# In the 2.0.x branch, Cursor.execute sometimes returned the cursor and sometimes the rowcount.  This proved very
# confusing when things went wrong and added very little value even when things went right since users could always
# use: cursor.execute("...").rowcount

def test_retcursor_delete(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(i int)")
    cursor.execute("insert into t1 values (1)")
    v = cursor.execute("delete from t1")
    assert v == cursor


def test_retcursor_nodata(cursor: pyodbc.Cursor):
    """
    This represents a different code path than a delete that deleted something.

    The return value is SQL_NO_DATA and code after it was causing an error.  We could use SQL_NO_DATA to step over
    the code that errors out and drop down to the same SQLRowCount code.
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


#
# misc
#

def test_lower_case(cnxn: pyodbc.Connection):
    "Ensure pyodbc.lowercase forces returned column names to lowercase."

    # Has to be set before creating the cursor, so we must recreate cursor.

    pyodbc.lowercase = True
    cursor = cnxn.cursor()

    cursor.execute("create table t1(Abc int, dEf int)")
    cursor.execute("select * from t1")

    names = [t[0] for t in cursor.description]
    names.sort()

    assert names == ["abc", "def"]

    # Put it back so other tests don't fail.
    pyodbc.lowercase = False


def test_row_description(cnxn: pyodbc.Connection):
    """
    Ensure Cursor.description is accessible as Row.cursor_description.
    """
    cursor = cnxn.cursor()
    cursor.execute("create table t1(a int, b char(3))")
    cnxn.commit()
    cursor.execute("insert into t1 values(1, 'abc')")

    row = cursor.execute("select * from t1").fetchone()

    assert cursor.description == row.cursor_description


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


def test_executemany_failure(cursor: pyodbc.Cursor):
    """
    Ensure that an exception is raised if one query in an executemany fails.
    """
    cursor.execute("create table t1(a int, b varchar(10))")

    params = [
        (1, 'good'),
        ('error', 'not an int'),
        (3, 'good'),
    ]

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
    cursor.execute("create table t1(a int, b int, c int, d int)")
    cursor.execute("insert into t1 values(1,2,3,4)")

    row = cursor.execute("select * from t1").fetchone()

    result = str(row)
    assert result == "(1, 2, 3, 4)"

    result = str(row[:-1])
    assert result == "(1, 2, 3)"

    result = str(row[:1])
    assert result == "(1,)"


def test_view_select(cursor: pyodbc.Cursor):
    # Reported in forum: Can't select from a view?  I think I do this a lot, but another test never hurts.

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


def test_autocommit(cnxn: pyodbc.Connection, connection_string: str):
    assert cnxn.autocommit is False  # PEP249, the default should be False

    othercnxn = pyodbc.connect(connection_string, autocommit=True)
    assert othercnxn.autocommit is True

    othercnxn.autocommit = False
    assert othercnxn.autocommit is False


def test_skip(cursor: pyodbc.Cursor):
    # Insert 1, 2, and 3.  Fetch 1, skip 2, fetch 3.

    cursor.execute("create table t1(id int)")
    for i in range(1, 5):
        cursor.execute("insert into t1 values(?)", i)
    cursor.execute("select id from t1 order by id")
    assert cursor.fetchone()[0] == 1
    cursor.skip(2)
    assert cursor.fetchone()[0] == 4


def test_sets_execute(cursor: pyodbc.Cursor):
    # Only lists and tuples are allowed.
    cursor.execute("create table t1 (word varchar (100))")
    words = {'a'}
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.execute("insert into t1 (word) VALUES (?)", [words])


def test_sets_executemany(cursor: pyodbc.Cursor):
    # Only lists and tuples are allowed.
    cursor.execute("create table t1 (word varchar (100))")
    words = {'a'}
    with pytest.raises(TypeError):
        cursor.executemany("insert into t1 (word) values (?)", [words])


def test_row_execute(cursor: pyodbc.Cursor):
    "Ensure we can use a Row object as a parameter to execute"
    cursor.execute("create table t1(n int, s varchar(10))")
    cursor.execute("insert into t1 values (1, 'a')")
    row = cursor.execute("select n, s from t1").fetchone()
    assert row is not None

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

    cursor.execute("create table t1(n int, s text)")
    cursor.execute("insert into t1 values (1, 'abc')")
    cursor.execute("select * from t1")

    # (I'm not sure the precision of an int is constant across different versions, bits, so I'm hand checking the
    # items I do know.

    # int
    t = cursor.description[0]
    assert t[0] == 'n'
    assert t[1] is int
    assert t[5] == 0       # scale
    assert t[6] is True    # nullable

    # text
    t = cursor.description[1]
    assert t[0] == 's'
    assert t[1] is str
    assert t[5] == 0       # scale
    assert t[6] is True    # nullable


def test_row_equal(cursor: pyodbc.Cursor):
    cursor.execute("create table t1(n int, s varchar(20))")
    cursor.execute("insert into t1 values (1, 'test')")
    row1 = cursor.execute("select n, s from t1").fetchone()
    row2 = cursor.execute("select n, s from t1").fetchone()
    b = (row1 == row2)
    assert b is True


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


def test_row_delete_column(cursor: pyodbc.Cursor):
    "Deleting a Row column raises instead of crashing"
    row = cursor.execute("select 1 as a").fetchone()
    with pytest.raises(TypeError):
        del row[0]
    with pytest.raises(TypeError):
        del row.a
    assert row.a == 1


def test_row_bad_name_map():
    "A Row whose column map points outside the row raises instead of reading past it"
    for index in (100000, -5):
        row = pyodbc.Row(("x",), {"a": index}, 1)
        with pytest.raises(IndexError):
            row.a


def test_row_compare_error():
    "An exception from comparing two values propagates out of the Row comparison"
    class Uncomparable:
        def __eq__(self, other):
            raise ValueError("no comparing")

    row1 = pyodbc.Row(("a",), {"a": 0}, Uncomparable())
    row2 = pyodbc.Row(("a",), {"a": 0}, Uncomparable())
    with pytest.raises(ValueError, match="no comparing"):
        row1 == row2  # noqa: B015


def test_row_compare_replaces_value():
    "The Row keeps a value alive while comparing it, even if the comparison replaces it"
    events = []

    class Value:
        def __eq__(self, other):
            events.append("eq")
            return NotImplemented

        def __del__(self):
            events.append("del")

    class Replacer:
        def __eq__(self, other):
            row[0] = None
            return NotImplemented

    row = pyodbc.Row(("a",), {"a": 0}, Value())
    assert Replacer() not in row
    assert events == ["eq", "del"]

    events.clear()
    row = pyodbc.Row(("a",), {"a": 0}, Value())
    assert not pyodbc.Row(("a",), {"a": 0}, Replacer()) == row
    assert events == ["eq", "eq", "del"]


def _test_context_manager(connection_string):
    # TODO: This is failing, but it may be due to the design of sqlite.  I've disabled it
    # for now until I can research it some more.

    # WARNING: This isn't working right now.  We've set the driver's autocommit to "off",
    # but that doesn't automatically start a transaction.  I'm not familiar enough with the
    # internals of the driver to tell what is going on, but it looks like there is support
    # for the autocommit flag.
    #
    # I thought it might be a timing issue, like it not actually starting a txn until you
    # try to do something, but that doesn't seem to work either.  I'll leave this in to
    # remind us that it isn't working yet but we need to contact the SQLite ODBC driver
    # author for some guidance.

    with pyodbc.connect(connection_string) as cnxn:
        cursor = cnxn.cursor()
        cursor.execute("begin")
        cursor.execute("create table t1(i int)")
        cursor.execute('rollback')

    # The connection should be closed now.
    with pytest.raises(pyodbc.Error):
        cnxn.execute('rollback')


def test_untyped_none(cursor: pyodbc.Cursor):
    # From issue 129
    value = cursor.execute("select ?", None).fetchone()[0]
    assert value is None


def test_large_update_nodata(cursor: pyodbc.Cursor):
    cursor.execute('create table t1(a blob)')
    hundredkb = 'x' * 100 * 1024
    cursor.execute('update t1 set a=? where 1=0', (hundredkb,))


def test_no_fetch(cursor: pyodbc.Cursor):
    # Issue 89 with FreeTDS: Multiple selects (or catalog functions that issue selects) without fetches seem to
    # confuse the driver.
    cursor.execute('select 1')
    cursor.execute('select 1')
    cursor.execute('select 1')


def test_connect_dict_only():
    # get the name of the ODBC driver used in these tests
    conn_str = os.environ.get('PYODBC_SQLITE')
    if conn_str:
        match = re.search(r'(^|;)driver={?([A-Z0-9 ()_.-]+)}?(;|$)', conn_str, flags=re.IGNORECASE)
        driver = match.group(2)
    else:
        driver = DEFAULT_DRIVER

    c = pyodbc.connect(driver=driver, database=':memory:')
    c.close()


def test_pickling(cnxn: pyodbc.Connection):
    crsr = cnxn.cursor()
    crsr.execute("create table t1(n int, s varchar(20))")
    crsr.execute("insert into t1 values (1, 'test1')")
    crsr.execute("insert into t1 values (2, 'test2')")
    cnxn.commit()
    original_rows = crsr.execute("select n, s from t1").fetchall()

    # connections cannot be pickled
    with pytest.raises(TypeError, match=r"cannot pickle"):
        pickle.dumps(cnxn)

    # cursors cannot be pickled
    with pytest.raises(TypeError, match=r"cannot pickle"):
        pickle.dumps(crsr)

    # rows can be pickled
    pickled_rows = pickle.dumps(original_rows)
    unpickled_rows = pickle.loads(pickled_rows)
    assert unpickled_rows == original_rows

    # pickling works for rows with duplicate column names
    original_rows = crsr.execute("select n, s, s from t1").fetchall()
    pickled_rows = pickle.dumps(original_rows)
    unpickled_rows = pickle.loads(pickled_rows)
    assert unpickled_rows == original_rows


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


def test_rows_as_dicts_fetchval(cursor: pyodbc.Cursor):
    "fetchval returns the first column even when rows are dicts"
    cursor.rows_as_dicts = True
    assert cursor.execute("select 42 as a, 1 as b").fetchval() == 42


@pytest.mark.parametrize("method, args", [
    ("tables", ()), ("tablePrivileges", ()), ("columns", ()), ("statistics", ("t1",)),
    ("rowIdColumns", ("t1",)), ("rowVerColumns", ("t1",)), ("primaryKeys", ("t1",)),
    ("foreignKeys", ()), ("getTypeInfo", ()), ("procedures", ()), ("procedureColumns", ()),
])
def test_catalog_on_closed_cursor(cursor: pyodbc.Cursor, method, args):
    "Catalog functions on a closed cursor raise instead of crashing"
    cursor.close()
    with pytest.raises(pyodbc.ProgrammingError, match="closed cursor"):
        getattr(cursor, method)(*args)


def test_fetch_after_column_name_decode_error(cnxn: pyodbc.Connection):
    "If column names can't be decoded, a later fetch raises instead of reading bad state"
    cnxn.setdecoding(pyodbc.SQL_WMETADATA, encoding="ascii")
    cursor = cnxn.cursor()
    with pytest.raises(UnicodeDecodeError):
        cursor.execute('select 1 as "é"')
    assert cursor.description is None
    with pytest.raises(pyodbc.ProgrammingError):
        cursor.fetchone()


def test_decimal_mode(cursor: pyodbc.Cursor):
    cnxn = cursor.connection
    assert cnxn.decimal_mode == 'binary'
    for mode in ('text', 'locale', 'binary'):
        cnxn.decimal_mode = mode
        assert cnxn.decimal_mode == mode
    with pytest.raises(ValueError):
        cnxn.decimal_mode = 'strict'
    with pytest.raises(TypeError):
        cnxn.decimal_mode = 1
    with pytest.raises(TypeError):
        del cnxn.decimal_mode
    assert cnxn.decimal_mode == 'binary'


@pytest.mark.parametrize('attr', ['decimal_mode', 'fetch_decimal_as_string'])
def test_decimal_mode_bool_deprecated(cursor: pyodbc.Cursor, attr):
    # The bool values select the paths fetch_decimal_as_string selected before 5.5.
    cnxn = cursor.connection
    with pytest.warns(FutureWarning, match=attr):
        setattr(cnxn, attr, True)
    assert cnxn.decimal_mode == 'locale'
    with pytest.warns(FutureWarning, match=attr):
        setattr(cnxn, attr, False)
    assert cnxn.decimal_mode == 'binary'


def test_fetch_decimal_as_string_read_deprecated(cursor: pyodbc.Cursor):
    cnxn = cursor.connection
    for mode, expected in [('binary', False), ('text', True), ('locale', True)]:
        cnxn.decimal_mode = mode
        with pytest.warns(FutureWarning, match='fetch_decimal_as_string'):
            assert cnxn.fetch_decimal_as_string is expected


def test_decimal_mode_bool_warning_as_error(cursor: pyodbc.Cursor):
    # An exception raised by the warnings filter propagates and leaves the mode unchanged.
    import warnings
    cnxn = cursor.connection
    with warnings.catch_warnings():
        warnings.simplefilter('error', FutureWarning)
        with pytest.raises(FutureWarning):
            cnxn.fetch_decimal_as_string = True
        with pytest.raises(FutureWarning):
            cnxn.fetch_decimal_as_string
    assert cnxn.decimal_mode == 'binary'


@pytest.mark.parametrize("initsize", [1, 2, 3, 5])
def test_readvar_initsize_tiny(cursor: pyodbc.Cursor, initsize):
    # A buffer smaller than one character plus the terminator made the driver write before the
    # buffer, and an odd size split UTF-16 characters.
    cursor.execute("create table t1(n varchar(100), b blob)")
    values = [("abcdéfghij", b"0123456789"), ("x", b"x"), ("", b"")]
    for value in values:
        cursor.execute("insert into t1 values (?, ?)", *value)
    cursor.connection.readvar_initsize = initsize
    rows = cursor.execute("select n, b from t1 order by length(n) desc").fetchall()
    assert [tuple(row) for row in rows] == values


@pytest.mark.parametrize("method", ["tablePrivileges", "statistics"])
@pytest.mark.parametrize("length", [32768, 65533, 70000])
def test_catalog_name_too_long(cursor: pyodbc.Cursor, method, length):
    # The length is a SQLSMALLINT.  65533 characters used to become SQL_NTS, so the driver read
    # past the end of the name looking for a terminator.
    with pytest.raises(ValueError):
        getattr(cursor, method)("x" * length)


def test_catalog_utf8_metadata(cursor: pyodbc.Cursor):
    # Catalog arguments encoded as UTF-8 for a W API used to end in a single NUL byte.
    cursor.connection.setdecoding(pyodbc.SQL_WMETADATA, encoding='utf-8')
    for name in ("t", "t1", "t12"):
        assert isinstance(cursor.columns(table=name).fetchall(), list)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16le"])
def test_catalog_unencodable_name(cursor: pyodbc.Cursor, encoding):
    "A catalog name that cannot be encoded raises the encoding error, not SystemError"
    cursor.connection.setdecoding(pyodbc.SQL_WMETADATA, encoding=encoding)
    with pytest.raises(UnicodeEncodeError):
        cursor.columns(table="t\ud800")


@pytest.mark.parametrize("sep", ["]", "z-a", "\\", "^"])
def test_set_decimal_separator_regex_characters(sep):
    # The separator was put into a regular expression character class unescaped, so "]" broke
    # number cleaning and "z-a" raised after the separator had already been replaced.
    saved = pyodbc.getDecimalSeparator()
    try:
        pyodbc.setDecimalSeparator(sep)
        assert pyodbc.getDecimalSeparator() == sep
    finally:
        pyodbc.setDecimalSeparator(saved)
    assert pyodbc.getDecimalSeparator() == saved


def test_deleted_module_settings(connection_string: str):
    "Deleting pyodbc.pooling, odbcversion, or lowercase uses the defaults instead of crashing"
    # The environment is allocated by the first connect, so this needs a new interpreter.
    script = """
import sys, pyodbc
del pyodbc.pooling, pyodbc.odbcversion, pyodbc.lowercase, pyodbc.native_uuid
cnxn = pyodbc.connect(sys.argv[1])
row = cnxn.execute("select 1 as Abc").fetchone()
print(row.Abc)
"""
    env = dict(os.environ)
    # Make sure the child imports the same pyodbc build.
    env["PYTHONPATH"] = os.pathsep.join([os.path.dirname(pyodbc.__file__),
                                         env.get("PYTHONPATH", "")])
    result = subprocess.run([sys.executable, "-c", script, connection_string], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1"


def test_nextset_closed_cursor(cursor: pyodbc.Cursor):
    cursor.close()
    with pytest.raises(pyodbc.ProgrammingError, match="closed cursor"):
        cursor.nextset()


@pytest.mark.parametrize("action", [
    lambda cur: cur.execute("select 1"),
    lambda cur: cur.fetchone(),
    lambda cur: cur.nextset(),
    lambda cur: cur.close(),
], ids=["execute", "fetchone", "nextset", "close"])
def test_output_converter_uses_cursor(cursor: pyodbc.Cursor, action):
    "An output converter that calls back into its cursor raises instead of crashing"
    # The call freed the column buffers the fetch was still reading.
    def convert(value):
        action(cursor)
        return value

    cursor.execute("create table t1(a varchar(10), b varchar(10), c varchar(10))")
    cursor.execute("insert into t1 values ('1', '2', '3')")
    cursor.connection.add_output_converter(pyodbc.SQL_VARCHAR, convert)
    cursor.execute("select a, b, c from t1")
    with pytest.raises(pyodbc.ProgrammingError, match="code it is running"):
        cursor.fetchone()

    # The cursor is still usable afterwards.
    cursor.connection.clear_output_converters()
    assert tuple(cursor.execute("select a, b, c from t1").fetchone()) == ('1', '2', '3')


def test_output_converter_uses_other_cursor(cursor: pyodbc.Cursor):
    "An output converter may still use another cursor of the same connection"
    other = cursor.connection.cursor()

    def convert(value):
        # The result is an integer, which this converter is not registered for.
        return other.execute("select length(?)", value.decode()).fetchval()

    cursor.execute("create table t1(a varchar(10), b varchar(10))")
    cursor.execute("insert into t1 values ('1', '22')")
    cursor.connection.add_output_converter(pyodbc.SQL_VARCHAR, convert)
    assert tuple(cursor.execute("select a, b from t1").fetchone()) == (1, 2)


def test_parameter_uses_cursor(cursor: pyodbc.Cursor):
    "A parameter whose Python code calls back into its cursor raises instead of crashing"
    from decimal import Decimal

    class D(Decimal):
        def as_tuple(self):
            cursor.execute("select 1, 2, 3 where 1 = ? and 2 = ?", 1, 2)
            return super().as_tuple()

    cursor.execute("create table t1(a varchar(10), b numeric(10, 2))")
    with pytest.raises(pyodbc.ProgrammingError, match="code it is running"):
        cursor.execute("insert into t1 values (?, ?)", 'x', D('1.5'))
    cursor.execute("insert into t1 values (?, ?)", 'x', Decimal('1.5'))


def test_executemany_closed_between_rows(cursor: pyodbc.Cursor):
    "executemany raises when the parameters' Python code closes the cursor between rows"
    cursor.execute("create table t1(a varchar(10))")

    def rows():
        yield ('1',)
        cursor.close()
        yield ('2',)

    with pytest.raises(pyodbc.ProgrammingError, match="closed cursor"):
        cursor.executemany("insert into t1 values (?)", rows())


def test_executemany_sequence_closes_cursor(cnxn: pyodbc.Connection):
    "executemany raises when the parameter list's __len__ or __getitem__ closes the cursor"
    class Rows(list):
        def __init__(self, items, cursor, close_in):
            super().__init__(items)
            self.cursor = cursor
            self.close_in = close_in

        def __len__(self):
            if self.close_in == '__len__':
                self.cursor.close()
            return list.__len__(self)

        def __getitem__(self, i):
            if self.close_in == '__getitem__' and i == 1:
                self.cursor.close()
            return list.__getitem__(self, i)

    cnxn.execute("create table t1(a varchar(10))")
    for close_in in ('__len__', '__getitem__'):
        cursor = cnxn.cursor()
        with pytest.raises(pyodbc.ProgrammingError, match="closed cursor"):
            rows = Rows([("x",), ("y",)], cursor, close_in)
            cursor.executemany("insert into t1 values (?)", rows)


def test_parameter_list_getitem_raises(cursor: pyodbc.Cursor):
    "An exception from a parameter list's __getitem__ is raised instead of crashing"
    class Params(list):
        def __getitem__(self, i):
            raise ValueError("no parameter")

    cursor.execute("create table t1(a varchar(10))")
    with pytest.raises(ValueError, match="no parameter"):
        cursor.execute("insert into t1 values (?)", Params(['x']))
    with pytest.raises(ValueError, match="no parameter"):
        cursor.executemany("insert into t1 values (?)", [Params(['x'])])
    with pytest.raises(ValueError, match="no parameter"):
        cursor.executemany("insert into t1 values (?)", Params([('x',)]))


def test_parameter_list_len_raises(cursor: pyodbc.Cursor):
    "An exception from a parameter list's __len__ is raised, and the SQL is not run"
    class Params(list):
        def __len__(self):
            raise ValueError("no length")

    cursor.execute("create table t1(a int)")
    cursor.execute("insert into t1 values (1)")
    with pytest.raises(ValueError, match="no length"):
        cursor.execute("delete from t1", Params([2]))
    assert cursor.execute("select count(*) from t1").fetchval() == 1


@pytest.mark.parametrize("method", ["tables", "columns"])
def test_metadata_codec_uses_cursor(cursor: pyodbc.Cursor, method):
    "A Python codec decoding column names that calls back into its cursor raises"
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
        cursor.execute("create table t1(a varchar(10))")
        cursor.connection.setdecoding(pyodbc.SQL_WMETADATA, encoding='pyodbc_test_reenter',
                                      ctype=pyodbc.SQL_WCHAR)
        with pytest.raises(pyodbc.ProgrammingError, match="code it is running"):
            getattr(cursor, method)()
    finally:
        codecs.unregister(search)
