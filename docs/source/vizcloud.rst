Uploading and Sharing Traces with vizcloud
==========================================

`viztracer.dev <https://viztracer.dev>`_ stores traces online, so that you can
open them in the browser and share them with a link. VizTracer talks to it in
two ways: the ``viztracer.cloud`` module for Python code, and the ``vizcloud``
command, which is a thin wrapper around the module. Everything the command
does can be done from Python; editing, deleting and rotating links are in the
module only for now.

Only reports written by VizTracer 2.0.0 or newer can be uploaded.

Sign In
-------

.. code-block::

    vizcloud auth login

This shows a short code and the address of a page on viztracer.dev. Open the
page in any browser, on any machine, enter the code and approve it. The command
then shows which account approved the code and, on a terminal, asks you to
confirm it. Say no if it is not yours: your traces would go to that account.

What you get is an access token that can read and write your traces and expires
after 90 days. It is listed under the name of your machine in **Settings** on
viztracer.dev, where you can also delete it.

For CI, or for a *read only* token, create a token yourself in **Settings**
under **Access tokens**. Pass it in ``VIZTRACER_TOKEN``, or save it with
``vizcloud auth login --with-token``.

The token is looked up in this order:

1. the ``token`` argument of ``VizCloud``
2. the ``VIZTRACER_TOKEN`` environment variable, which suits CI
3. the token saved by ``vizcloud auth login``

Treat the token like a password. ``vizcloud auth login`` saves it in your user
configuration folder: ``$XDG_CONFIG_HOME/viztracer/credentials.json``
(``~/.config`` by default), or ``%APPDATA%\viztracer`` on Windows. On Linux and
macOS the file is created readable by you only. On Windows it has the
permissions of your profile folder, which other users normally cannot read.

The ``VIZTRACER_URL`` environment variable points the command at another
address, such as a staging site. A saved token is only used for the address it
was saved for, but ``VIZTRACER_TOKEN`` is sent to whatever ``VIZTRACER_URL``
names, so set the two together.

Python API
----------

.. code-block:: python

    from viztracer.cloud import VizCloud

    cloud = VizCloud(token="vt_pat_...")
    trace = cloud.upload("result.json", tags=["ci"], strip_source=True)
    print(trace.view_url)

.. py:class:: VizCloud(token=None, url=None, timeout=60)

    A client for viztracer.dev.

    :param token: an access token. ``None`` uses ``VIZTRACER_TOKEN`` or the
        saved token. ``False`` never looks for one, which is enough to
        download shared traces.
    :param str url: the address of the service. A token passed in ``token``
        is only sent to viztracer.dev unless ``url`` is passed as well.
    :param float timeout: seconds to wait for the service

    .. py:method:: upload(path, *, title=None, description="", tags=(), strip_source=False, anonymize_paths=False, progress=None)

        Upload a ``.json`` or gzipped report and return a :py:class:`Trace`.
        The new trace is private.

        :param str title: up to 120 characters; the file name without
            ``.json`` or ``.json.gz`` by default. Lengths are counted as the
            website counts them, in UTF-16 units: an emoji counts as two.
        :param str description: up to 500 characters
        :param tags: up to 10 tags of up to 24 characters each. A comma
            separates tags.
        :param bool strip_source: leave the source code stored in the report
            out of the upload
        :param bool anonymize_paths: replace the home, project, library and
            standard library folders in recorded paths with short names such
            as ``<project>/``
        :param progress: called as ``progress(phase, done, total)``, where
            ``phase`` is ``reading``, ``scrubbing``, ``compressing`` or
            ``uploading`` and ``total`` may be ``None``

        Sizes and quotas depend on your account and are checked against
        :py:meth:`me` before the trace is sent.

        An upload is never retried, because every successful upload creates a
        new trace. If it fails with a :py:class:`TransportError` whose
        ``outcome_unknown`` is true, check :py:meth:`list` before uploading
        again.

    .. py:method:: download(target, output=None, *, overwrite=False, decompress=None, progress=None)

        Download a trace and return the path written.

        :param str target: the id of one of your traces, its address
            (``https://viztracer.dev/t/<id>``) or a share link
            (``https://viztracer.dev/s/<token>``). A share link needs no token.
        :param output: a file path, a folder, or a binary file object.
            By default the file is ``<trace id>.json.gz`` in the current folder.
        :param bool overwrite: replace an existing file instead of raising
            ``FileExistsError``
        :param bool decompress: write JSON instead of gzip. By default this
            happens when the output path ends in ``.json``.

        A share link can come from anyone, so a download never writes more
        than 512 MiB, compressed or decompressed. That is more than any trace
        takes. Past it, :py:class:`DownloadError` is raised and no file is
        left; a file object has by then received the first 512 MiB.

    .. py:method:: list(*, query=None, tag=None, visibility=None, sort="created_desc", limit=None)

        Iterate over your traces, fetching more from the service as needed.

        :param str query: only traces whose title or description match
        :param str tag: only traces with this tag
        :param str visibility: ``"private"`` or ``"unlisted_link"``
        :param str sort: ``"created_desc"``, ``"created_asc"`` or ``"size_desc"``
        :param int limit: the most traces to return; ``None`` returns all

    .. py:method:: get(trace_id)

        Return one of your traces.

    .. py:method:: update(trace_id, *, title=None, description=None, tags=None, visibility=None, extend_expiry=False)

        Change a trace and return it. ``None`` leaves a field as it is; use
        ``""`` or ``[]`` to clear the description or the tags.

        ``visibility="unlisted_link"`` creates a public link, available as
        ``share_url``: anyone who has the link can view and download the
        trace. ``visibility="private"`` removes the link.
        ``extend_expiry=True`` restarts the retention period.

        .. code-block:: python

            trace = cloud.upload("result.json")
            if not trace.has_source_code:
                trace = cloud.update(trace.id, visibility="unlisted_link")
                print(trace.share_url)

    .. py:method:: rotate_share_link(trace_id)

        Replace the public link of a shared trace and return the new one. The
        old link stops working.

    .. py:method:: delete(trace_id)

        Delete a trace permanently.

    .. py:method:: device_login(name="VizTracer CLI")

        Start a sign-in that the user approves in a browser, and return a
        :py:class:`DeviceLogin`. The client needs no token for this.

        :param str name: what the new token is called in the website settings,
            up to 64 characters

        .. code-block:: python

            from viztracer.cloud import VizCloud, save_token

            cloud = VizCloud(token=False)
            login = cloud.device_login()
            print(f"Open {login.verification_url} and enter {login.user_code}")
            token = login.wait()
            # Anyone who sees the code can approve it with their own account.
            account = VizCloud(token, cloud.url).me()
            print("Signed in as", account.user["email"])
            save_token(token, cloud.url)

    .. py:method:: me()

        Return an :py:class:`Account`: the ``user`` and ``token`` in use, and
        the account's ``limits`` and ``usage``.

.. py:class:: DeviceLogin

    A sign-in that waits for approval, with the attributes ``user_code``,
    ``verification_url`` and ``expires_at``.

    .. py:method:: wait()

        Block until the user decides, and return the new access token. It is
        not saved. Raises :py:class:`AuthenticationError` if the user denies
        the request or the code expires.

.. py:class:: Trace

    A trace stored on viztracer.dev, with the attributes ``id``, ``title``,
    ``description``, ``tags``, ``visibility``, ``has_source_code``,
    ``is_scrubbed``, ``summary``, ``view_url``, ``share_url`` (``None`` unless
    shared), ``compressed_bytes``, ``created_at``, ``updated_at`` and
    ``expires_at``. Times are timezone-aware ``datetime`` objects. ``raw`` is
    the record as the service sent it.

.. py:function:: scrub_trace(trace, *, strip_source=True, anonymize_paths=True)

    Return a scrubbed copy of a report loaded with ``json.load``, without
    uploading anything. The input is not changed.

    Scrubbing removes the source code VizTracer stores for the viewer, and
    anonymizes paths. It does not touch anything else that was recorded:
    arguments, return values, variables, exception messages, thread names,
    custom events, and print, logging and audit events. These can hold private
    data too; ``--log_audit compile`` even records source code. Home folders are
    recognized in the usual places, such as ``/home``, ``/Users`` and
    ``C:\Users``, but not in ``/export/home``. Paths outside the home, library and
    project folders, such as ``/srv/app/run.py``, are kept, and a report has a
    project folder only if all of the user's own files share one.

.. py:function:: save_token(token, url=None)
.. py:function:: delete_token(url=None)
.. py:function:: load_token(url=None)

    Save, forget or read the token that ``vizcloud auth login`` manages.

Errors
~~~~~~

Every error raised on purpose derives from ``VizCloudError``:

* ``APIError``: the service refused the request. ``code`` is the service's
  error code, such as ``QUOTA_EXCEEDED`` or ``NOT_FOUND``; ``status``,
  ``details``, ``request_id`` and ``retry_after`` give the rest.
* ``AuthenticationError``: a kind of ``APIError`` for a missing or rejected
  token, a read-only token used for a change, or a sign-in that was not
  approved.
* ``LimitError``: the upload would exceed an account limit (``limit``,
  ``value``, ``maximum``). Nothing was sent.
* ``UnsupportedTraceError``: the file is not a report from VizTracer 2.0.0 or
  newer.
* ``TransportError``: the service could not be reached or sent an unusable
  reply.
* ``DownloadError``: the file server refused a download, or the file is damaged
  or larger than a trace can be.

Invalid arguments raise ``ValueError`` and file problems raise ``OSError``.

Command Line
------------

.. code-block::

    vizcloud auth login
    vizcloud upload result.json
    vizcloud list
    vizcloud download tr_0123456789abcdef

Every command has ``--help``, and ``-q`` to print only results
and errors. Results go to standard output and everything else to standard
error, so a script can capture the result. The exit status is 0 on success, 1
if something failed and 2 for a mistake in the command line.

.. code-block::

    url=$(vizcloud upload result.json)

Accounts
~~~~~~~~

.. code-block::

    vizcloud auth login                         # approve a code in the browser
    vizcloud auth login --web                   # also open the page for it
    vizcloud auth login --with-token            # paste an access token instead
    vizcloud auth login --with-token < token.txt
    vizcloud auth status
    vizcloud auth logout

``vizcloud auth status`` shows the account, the token in use and how much of
the account's limits is used. It exits with status 1 when you are not signed
in. ``vizcloud auth logout`` forgets the saved token; delete the token in the
website settings to revoke it.

Upload
~~~~~~

.. code-block::

    vizcloud upload result.json
    vizcloud upload result.json -t "Slow import" -d "After the cache change" --tag ci,nightly
    vizcloud upload runs/*.json.gz

The address of each uploaded trace is printed, one per line. A file that is
not a VizTracer 2.0.0+ report, or is too large, is skipped with a message, the
other files are still uploaded, and the exit status is 1. An error from the
service, such as a rejected token, stops the batch.

``runs/*.json.gz`` is expanded by your shell. In the Windows command prompt,
which does not expand it, name the files one by one.

To scrub a trace before it leaves your machine:

.. code-block::

    vizcloud upload result.json --strip-source
    vizcloud upload result.json --anonymize-paths
    vizcloud upload result.json --scrub          # both

``--share`` creates a public link and prints it instead of the private
address. If the trace still contains source code you are asked to confirm;
``--yes`` skips the question, and without a terminal ``--yes`` is required.

.. code-block::

    vizcloud upload result.json --scrub --share

``--web`` opens the uploaded trace in the browser, and ``--json`` prints one
JSON document with an entry for every file, including those not attempted.

Download
~~~~~~~~

.. code-block::

    vizcloud download tr_0123456789abcdef
    vizcloud download https://viztracer.dev/s/<token> -o shared.json
    vizcloud download tr_0123456789abcdef -o - --decompress | jq .metadata

A trace is saved as ``<trace id>.json.gz`` in the current folder. ``-o`` picks
another file or folder, and a name ending in ``.json`` is written
decompressed. An existing file is kept unless ``--force`` is given. Share
links can be downloaded without signing in.

A download stops with an error, and leaves no file, if it would write more
than 512 MiB. No trace is that large, but a file made to expand when
decompressed can be. Standard output has by then received the first 512 MiB.

List
~~~~

.. code-block::

    vizcloud list
    vizcloud list --search import --tag ci
    vizcloud list --all --json

The 25 newest traces are shown; use ``--limit`` or ``--all`` for more. On a
terminal the output is a table. When piped it is tab-separated: id, title,
size in bytes, creation time, visibility and tags.
