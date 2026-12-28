"""A pytest plugin that the mutation workers load on every system (``-p loopback``).

On Windows every asyncio event loop makes its self-pipe from a loopback TCP
connection, and a closed connection keeps its port in TIME_WAIT for minutes.
The Python suite opens about 900 event loops per run, so four workers running
it side by side used up the 16,384 dynamic ports within a minute, and a new
loop then waited forever to accept its own connection. Closing both ends
without lingering leaves no TIME_WAIT. Nothing under test opens a socket pair,
and other systems make socket pairs without TCP, so the plugin changes nothing
there.
"""

import socket
import struct
import sys

if sys.platform == "win32":
    _socketpair = socket.socketpair

    def _without_time_wait(*args, **kwargs):
        pair = _socketpair(*args, **kwargs)
        for end in pair:
            # struct linger {u_short l_onoff; u_short l_linger;} on Windows.
            end.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
        return pair

    socket.socketpair = _without_time_wait
