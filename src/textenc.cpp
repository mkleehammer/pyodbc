
#include "pyodbc.h"
#include "wrapper.h"
#include "textenc.h"

void SQLWChar::init(PyObject* src, const TextEnc& enc)
{
    // Initialization code common to all of the constructors.
    //
    // Convert `src` to SQLWCHAR.

    static PyObject* nulls = NULL;

    if (src == 0 || src == Py_None)
    {
        psz = 0;
        isNone = true;
        return;
    }

    isNone = false;

    // There is deliberately no shortcut returning PyUnicode_AsUTF8 for UTF-8: these buffers go
    // to the W APIs with SQL_NTS, and that string ends in one NUL byte, not the NUL character
    // the driver looks for.  The bytes below end in four NULs, enough for any SQLWCHAR size.

    PyObject* pb = 0;

    if (!pb && PyUnicode_Check(src))
        pb = PyUnicode_AsEncodedString(src, enc.name, "strict");

    if (pb)
    {
        // Careful: Some encodings don't return bytes.
        if (!PyBytes_Check(pb))
        {
            PyErr_Format(PyExc_TypeError, "Encoding '%s' did not return bytes", enc.name);
            psz = 0;
            Py_DECREF(pb);
            return;
        }
        
        if (!nulls)
        {
            nulls = PyBytes_FromStringAndSize("\0\0\0\0", 4);
            if (!nulls)
            {
                psz = 0;
                Py_DECREF(pb);
                return;
            }
        }

        PyBytes_Concat(&pb, nulls);
        if (!pb)
        {
            psz = 0;
            return;
        }
    } else {
        // The encoding failed, so leave its exception set.  Callers check isValid() and
        // return.
        psz = 0;
    }

    if (pb) {
        bytes.Attach(pb);
        psz = (SQLWCHAR*)PyBytes_AS_STRING(pb);
    }
}


PyObject* TextEnc::Encode(PyObject* obj) const
{
    PyObject* bytes = PyCodec_Encode(obj, name, "strict");

    if (bytes && PyErr_Occurred())
    {
        // REVIEW: Issue #206.  I am not sure what is going on here, but PyCodec_Encode
        // sometimes returns bytes but *also* sets an exception saying "'ascii' codec can't
        // encode characters...".  I assume the ascii is from my sys encoding, but it seems to
        // be a superfluous error.  Since Cursor.fetchall() looks for exceptions this extraneous
        // error causes us to throw an exception.
        //
        // I'm putting in a work around but we should track down the root cause and report it
        // to the Python project if it is not ours.

        PyErr_Clear();
    }

    if (bytes && !PyBytes_Check(bytes))
    {
        // The callers read the result with the PyBytes macros, so a codec that returns
        // something else would have them read another object's memory as the buffer and its
        // length.  PyCodec_Encode, unlike PyUnicode_AsEncodedString, does not check that the
        // codec is a text encoding: rot13, for one, returns a str.
        PyErr_Format(PyExc_TypeError, "Encoding '%s' did not return bytes", name);
        Py_DECREF(bytes);
        return 0;
    }

    return bytes;
}



PyObject* TextBufferToObject(const TextEnc& enc, const byte* pbData, Py_ssize_t cbData)
{
    // cbData
    //   The length of data in bytes (cb == 'count of bytes').

    // NB: In each branch we make a check for a zero length string and handle it specially
    // since PyUnicode_Decode may (will?) fail if we pass a zero-length string.  Issue #172
    // first pointed this out with shift_jis.  I'm not sure if it is a fault in the
    // implementation of this codec or if others will have it also.

    //  PyObject* str;

    if (cbData == 0)
        return PyUnicode_FromStringAndSize("", 0);

    switch (enc.optenc)
    {
        case OPTENC_UTF8:
            return PyUnicode_DecodeUTF8((char*)pbData, cbData, "strict");

        case OPTENC_UTF16: {
            int byteorder = BYTEORDER_NATIVE;
            return PyUnicode_DecodeUTF16((char*)pbData, cbData, "strict", &byteorder);
        }

        case OPTENC_UTF16LE: {
            int byteorder = BYTEORDER_LE;
            return PyUnicode_DecodeUTF16((char*)pbData, cbData, "strict", &byteorder);
        }

        case OPTENC_UTF16BE: {
            int byteorder = BYTEORDER_BE;
            return PyUnicode_DecodeUTF16((char*)pbData, cbData, "strict", &byteorder);
        }

        case OPTENC_LATIN1:
            return PyUnicode_DecodeLatin1((char*)pbData, cbData, "strict");
    }

    // The user set an encoding by name.
    return PyUnicode_Decode((char*)pbData, cbData, enc.name, "strict");
}
