# mosh-rs 0.1.7

Remote programs now see the local terminal's default foreground and background
colors. The client queries them with OSC 10 and 11 when it enters raw mode and
sends them to the server after each attach. OSC 10 and 11 queries and OSC 110
and 111 resets on the server use these colors, so programs that choose a light
or dark theme from the terminal background, such as Codex and Claude Code, no
longer draw dark-theme UI inside light terminals. Colors set by applications
stay in effect.

Colors arrive after the first attach. A query the remote command makes before
then still receives the built-in black background. Programs started from the
remote shell are unaffected.

Install 0.1.7 on both endpoints before starting a new session. This release uses
protocol v9 and ALPN `mosh-rs/9`. The new client cannot resume older-protocol
workers. Keep existing older-protocol sessions on their current clients until
those sessions end.
