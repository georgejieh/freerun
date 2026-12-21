# Security

freerun records the screen and audio of the computer it runs on, so a flaw in it can expose what a user sees and hears.

## Reporting a problem

Report it privately through GitHub's "Report a vulnerability" button on this repository's Security tab. Do not open a public issue. Expect a first reply within seven days.

## Design rules

- Recording starts only after the user approves it, and an indicator shows while it runs.
- Recordings stay on the user's machine and expire. Only the frames and audio of a read the model asks for are sent, and only to the model provider the user has configured in Hermes.
- freerun never reads, stores or sends a credential. Model requests it makes on its own go through Hermes, which attaches the user's sign-in.
- The daemon's pipe accepts connections only from the same user.

The recording parts do not exist yet, so the first three rules are requirements for them. The last is in place on Windows: the pipe's access list admits the current user only and it refuses remote clients; the daemon refuses to start if another process already owns the pipe's name; and every connection begins with the attach handshake over the key in `daemon.json`, a file only the user can read, so the daemon serves only processes that can read it and the plugin sends nothing to a pipe that cannot prove it holds the key. [ARCHITECTURE.md](docs/ARCHITECTURE.md) describes the handshake.
