# EmberBSD-Ports controller fixture

This fixture copies files from [EmberBSD-Ports commit b5f357fbc](https://github.com/oxtech-ember/EmberBSD-Ports/commit/b5f357fbc81533be500511ece2850fb1fabb409a).
The test verifies each Git blob ID before it uses the controller.

The fixture contains the real cross-bulk controller, its stage supervisor and
the helper scripts used by this test. The test supplies its own `bmake` stub.
The exact source paths and blob IDs are pinned in
[`test_source_wave.py`](../../test_source_wave.py). The repository source is
`oxtech-ember/EmberBSD-Ports`.
