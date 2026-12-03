# mosh-rs 0.1.8

Sessions now follow light and dark changes of the local terminal. The client
enables DEC mode 2031 on terminals that support it and refreshes the local
default colors when the terminal reports a new scheme. Focus-in also refreshes
them, at most once per second, for terminals without 2031. Resuming from
suspension queries the colors again. Remote programs that read OSC 10 and 11 or
query `CSI ? 996 n` see the new colors without reconnecting.

The server implements mode 2031 for remote programs. A program that enables it
receives `CSI ? 997 ; 1 n` or `CSI ? 997 ; 2 n` when a local terminal scheme
change moves the background it sees between dark and light. Programs that only read colors at startup
still need a restart to pick up a change.

This release keeps protocol v9 and ALPN `mosh-rs/9`. Install 0.1.8 on both
endpoints; scheme following needs the new client and server.
