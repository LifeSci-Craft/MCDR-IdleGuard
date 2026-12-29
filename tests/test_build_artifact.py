"""打包器的回归测试（REPO-19 / REPO-20）。

两条都是"打包器自己的承诺与实现对不上"：

* **REPO-19**：`build.py` 的 docstring 与 stdout 都写「CHANGELOG 只留最新一版」，
  而 `build_mcdr()` 以前对它走普通 `packaged_bytes` —— 仓库里的文件恰好只有一节，
  所以看不出问题；一旦某次发版忘了删，历史条目会全部进包，而 `check_artifact.py` 也不查。
* **REPO-20**：`_zip_info()` 漏了 `create_system`，它由打包机自己决定（win32 = 0/FAT，
  其他 = 3/unix），于是同一棵源码在 Windows 与 Linux 上打出不同字节 ——
  "按 tag 重新构建、比对 sha256"这条验证方式跨系统就失败。
"""
from __future__ import annotations

import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tools.build as build  # noqa: E402


def test_changelog_is_not_shipped_in_mcdr(tmp_path, monkeypatch):
    """CHANGELOG.md 留在仓库与 GitHub Releases，不再打进 .mcdr 包体。"""
    monkeypatch.setattr(build, 'OUTPUT_DIR', str(tmp_path))
    target = build.build_mcdr(build.collect_files(), build.read_version())
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
    assert 'CHANGELOG.md' not in names
    assert f'{build.PLUGIN_ID}/CHANGELOG.md' not in names


def test_every_zip_member_pins_create_system(tmp_path, monkeypatch):
    """不钉 create_system 时，同一棵源码在 Windows 与 Linux 上 sha256 不同。"""
    monkeypatch.setattr(build, 'OUTPUT_DIR', str(tmp_path))
    target = build.build_mcdr(build.collect_files(), build.read_version())
    with zipfile.ZipFile(target) as archive:
        systems = {info.filename: info.create_system for info in archive.infolist()}
    assert systems, '产物是空的'
    assert set(systems.values()) == {3}, systems


def test_the_artifact_metadata_carries_a_homepage_and_a_license(tmp_path, monkeypatch):
    """REPO-18 / REPO-33：主页与许可证在任何 MCDR 版本上都不该是空的。"""
    metadata = json.load(open(build.METADATA, encoding='utf-8'))
    assert metadata['author'] == ['Pau1am']
    assert metadata.get('link'), 'legacy 的 link 是空的（2.13–2.15 读的就是它）'
    assert (metadata.get('links') or {}).get('homepage') == metadata['link']
    assert metadata.get('license') == 'MIT'
    assert 'authors' not in metadata, '2.16 会把 authors 与 legacy author 合并成两个同名作者'


def test_blank_docstrings_strips_class_attribute_docstrings_and_preserves_lines():
    source = (
        'class Demo:\n'
        '    """class doc"""\n'
        '    x: int = 1\n'
        '    """attr x doc\n'
        '    multiline"""\n'
        '    y: str = "keep"\n'
        '    "attr y doc"\n'
        '\n'
        'class OnlyDocs:\n'
        '    """only doc"""\n'
        '    "second doc"\n'
    )
    stripped = build._blank_docstrings(source)
    assert len(stripped.splitlines()) == len(source.splitlines())
    assert 'class doc' not in stripped
    assert 'attr x doc' not in stripped
    assert 'attr y doc' not in stripped
    assert 'only doc' not in stripped
    assert 'second doc' not in stripped
    assert '"keep"' in stripped
    compile(stripped, '<test>', 'exec')


def test_build_mcdr_minifies_json_and_drops_requirements_txt(tmp_path, monkeypatch):
    monkeypatch.setattr(build, 'OUTPUT_DIR', str(tmp_path))
    target = build.build_mcdr(build.collect_files(), build.read_version())
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
        assert f'{build.PLUGIN_ID}/requirements.txt' not in names
        meta_raw = archive.read('mcdreforged.plugin.json').decode('utf-8')
        assert '\n' not in meta_raw
        assert json.loads(meta_raw)['id'] == build.PLUGIN_ID
        zh_raw = archive.read(f'{build.PLUGIN_ID}/lang/zh_cn.json').decode('utf-8')
        assert '\n' not in zh_raw
        assert isinstance(json.loads(zh_raw), dict)
