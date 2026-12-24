# Development

[Home](../README.md)

Runtime code lives in `mergerfs_quota/`. The package has no third-party Python
runtime dependencies. Live filesystem operations require Linux; model and
delivery tests can also run on other platforms.

## Regression tests

```sh
python3 -B -m unittest discover -s tests
```

Some test and helper filenames retain their original regression identifiers
(`rc*`); they do not represent the current public version. Historical evidence
verifiers are retained as regression-test dependencies. Their standalone
commands require private, archived laboratory inputs and are not the release
workflow for this preview. Environment-specific VM and server drivers are not
part of the public checkout.

## Reproducible wheel

Use Python 3.10 or newer for the pinned build toolchain (the installed package
supports Python 3.9+). Download the two build inputs into a separate directory:

```sh
python3 -m pip download --only-binary=:all: --no-deps \
  --dest /tmp/mq-build-tools pip==25.1.1 setuptools==84.2.1
python3 -B tools/build_clean.py /tmp/mq-build-tools dist/build-one
python3 -B tools/check_build_isolation.py /tmp/mq-build-tools dist/build-two
cmp dist/build-one/mergerfs_quota-1.0.0b1-py3-none-any.whl \
    dist/build-two/mergerfs_quota-1.0.0b1-py3-none-any.whl
python3 -B tools/test_installed_rc32.py \
  dist/build-one/mergerfs_quota-1.0.0b1-py3-none-any.whl \
  dist/build-one/installed-tests.log
```

Use fresh output paths. Build tools are checksum-verified and the backend runs
in a disposable isolated environment without network access. Installed-package
tests run against the wheel in a separate environment. The source archive and
checksums for a release must come from its exact Git tag.
