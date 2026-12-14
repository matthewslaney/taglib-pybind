# Releasing

`.github/workflows/release.yml` builds the sdist and the wheels on every push to `main`, on tags and on pull requests
that change the build, and tests each of them. When a GitHub release is published it also uploads them to PyPI.

## Once: let GitHub publish to PyPI

PyPI's trusted publishing lets the workflow upload without a token stored anywhere.

1. On PyPI, under *Your account → Publishing*, add a pending publisher for the project `taglib-pybind`: owner
   `matthewslaney`, repository `taglib-pybind`, workflow `release.yml`, environment `pypi`.
2. On GitHub, under *Settings → Environments*, create the environment `pypi`. Adding yourself as a required reviewer
   makes each upload wait for your approval (leave *Prevent self-review* off, or you can't approve your own release);
   under *Deployment branches and tags*, allowing only tags matching `v*` keeps branches from publishing. It needs no
   secrets.

To try a release first, do the same on TestPyPI and point the publish step at it
(`repository-url: https://test.pypi.org/legacy/`).

## Each release

1. Set `version` in `pyproject.toml`, commit and push, and wait for the tests and release workflows to pass.
2. Tag the commit (`git tag v0.1.0 && git push origin v0.1.0`) and publish a GitHub release from the tag.
3. The release workflow builds everything again from the tag and, once the `pypi` environment allows it, uploads the
   sdist and every wheel.

## What the sdist holds

The sdist carries TagLib's source archive (`third_party/taglib-2.3.2.tar.gz`, which git ignores) as well as
`patches/`, so it builds without a network connection and gives its recipients the exact MPL-covered source used. The
workflow downloads the archive and checks its SHA-256 before building the sdist. To build one by hand:

```bash
mkdir -p third_party
curl -fL -o third_party/taglib-2.3.2.tar.gz \
  https://github.com/taglib/taglib/releases/download/v2.3.2/taglib-2.3.2.tar.gz
python -m build --sdist   # CMake checks the archive's SHA-256 when the sdist is built into a wheel
```

When TagLib is upgraded, change its version and SHA-256 in `CMakeLists.txt`, `pyproject.toml` (`sdist.include`),
`.github/workflows/release.yml` and this file.
