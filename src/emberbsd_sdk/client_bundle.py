# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Create the client zipapp from the SDK source."""

from pathlib import Path
import zipfile


def release_root():
    """Use the same public certificate in the source checkout and the zipapp."""
    if not Path(__file__).is_file():
        from importlib.resources import files
        return files(__package__).joinpath('emberbsd-release-root.pem').read_bytes()
    return (Path(__file__).resolve().parents[2] / 'trust/emberbsd-release-root.pem').read_bytes()


def package_client(output, *, bootstrap=False):
    source = Path(__file__).resolve().parents[2]
    entry = 'client_entry import client_main as main' if bootstrap else 'client_entry import main'
    with Path(output).open('xb') as stream:
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('__main__.py', 'from emberbsd_sdk.' + entry + '\nraise SystemExit(main())\n')
            for path in sorted((source / 'src/emberbsd_sdk').rglob('*.py')):
                archive.write(path, str(path.relative_to(source / 'src')))
            archive.writestr('emberbsd_sdk/emberbsd-release-root.pem', release_root())
            archive.write(source / 'LICENSE', 'LICENSE')
