#ifndef BCPEXECUTEMANY_H
#define BCPEXECUTEMANY_H

struct Cursor;

void BcpExecuteMany_init();

// Carries out Cursor.executemany with the BCP API, for a cursor with use_bcp_fast set.
//
// Everything that could make BCP store something other than the plain fast_executemany path would
// is checked before the bulk copy starts, in which case false is returned so the caller runs the
// plain path.  That includes the setinputsizes entries in effect, under which the plain path sends
// each value as the entry's type for the server to convert.  Once rows are being sent, any failure
// rolls back everything this call sent (its own transaction in autocommit mode, a savepoint
// otherwise) and raises.
//
// Returns false to fall back to the plain path (no Python exception set), true when handled:
// either done, with cur->rowcount set, or failed with a Python exception set.
bool BcpExecuteMany(Cursor* cur, PyObject* pSql, PyObject* param_seq);

#endif // BCPEXECUTEMANY_H
