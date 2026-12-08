"""Cloud (Linux) test-only substitutions. Never used by the product.

The product runs only on Windows. These hooks let Linux cloud tests reach code that sits
behind Windows-only checks; the Windows checks themselves stay unverified in the cloud and
must be confirmed on the user's Windows PC.

scripts/cloud_test.sh puts this folder on PYTHONPATH and sets the switches below.
Nothing runs on Windows (os.name == 'nt').

- (2026-11-05) The product now bundles NanumGothic, so the old font hook was removed.
- LIVECUE_CLOUD_TEST_POSIX_PATHS=1: material file import also accepts absolute POSIX
  paths under this repository's .work/ folder (where tests write synthetic files).
  Every other path, including all Windows paths, still goes through the unchanged product
  functions, so the Windows path-rule tests keep testing the real rules.
  For .work/ paths a POSIX copy of validate_import/load_import keeps every other check;
  only the Windows-only parts are replaced: drive-letter path -> absolute POSIX path,
  the os.name gate and os.path.isreserved are dropped, and the reparse-point attribute
  check becomes a symlink check.
  If the product source no longer matches, import fails loudly instead of skipping.
- The PDF parser's Windows Job Object sandbox is deliberately NOT bypassed.
"""
import importlib.abc
import inspect
import os
import sys

MATERIAL_CHANNEL = 'backend.livecue.application.material_edit_channel'


_PATH_EDITS = {
    'validate_import': (
        ('path = PureWindowsPath(command.path)', 'path = Path(command.path)'),
        ("len(path.drive) != 2 or path.drive[1] != ':' or", ''),
    ),
    'load_import': (
        ("os.name != 'nt' or os.path.isreserved(command.path) or ", ''),
        ('info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT', 'stat.S_ISLNK(info.st_mode)'),
    ),
}


def _patch_material_channel(module):
    # Re-create only the two functions. Re-running the whole module would make new command
    # classes and break the product's `type(command) is ...` checks.
    namespace = dict(module.__dict__)
    for name, edits in _PATH_EDITS.items():
        source = inspect.getsource(getattr(module, name))
        for old, new in edits:
            if source.count(old) != 1:
                raise RuntimeError(f'cloud test path hook out of date: {name}: {old!r}')
            source = source.replace(old, new)
        exec(compile(source, module.__file__, 'exec'), namespace)
    work = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), '.work') + os.sep

    def is_work_path(command):
        path = getattr(command, 'path', None)
        return type(path) is str and path.startswith(work)

    product_validate, product_load = module.validate_import, module.load_import
    posix_validate, posix_load = namespace['validate_import'], namespace['load_import']

    def validate_import(command):
        return (posix_validate if is_work_path(command) else product_validate)(command)

    def load_import(command, cancellation):
        return (posix_load if is_work_path(command) else product_load)(command, cancellation)

    # posix_load calls validate_import through its own namespace: keep it on the POSIX copy.
    module.validate_import = validate_import
    module.load_import = load_import


class _PatchLoader(importlib.abc.Loader):
    def __init__(self, inner, patch):
        self.inner = inner
        self.patch = patch

    def create_module(self, spec):
        return self.inner.create_module(spec)

    def exec_module(self, module):
        self.inner.exec_module(module)
        self.patch(module)


class _PatchFinder(importlib.abc.MetaPathFinder):
    def __init__(self, patches):
        self.patches = patches

    def find_spec(self, name, path, target=None):
        patch = self.patches.get(name)
        if patch is None:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, 'find_spec'):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None and spec.loader is not None:
                spec.loader = _PatchLoader(spec.loader, patch)
                return spec
        return None


if os.name != 'nt':
    _patches = {}
    if os.environ.get('LIVECUE_CLOUD_TEST_POSIX_PATHS') == '1':
        _patches[MATERIAL_CHANNEL] = _patch_material_channel
    if _patches:
        sys.meta_path.insert(0, _PatchFinder(_patches))
