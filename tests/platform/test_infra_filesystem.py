"""Tests for the markdown document store and tags.yaml store."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from docir.modules.documents.domain.entities.document import Document
from docir.modules.documents.domain.value_objects.relations import RelatedRef
from docir.modules.tags.domain.entities.tag import Tag
from docir.platform.errors import (
    DocumentNotFoundError,
    DuplicateDocumentIdError,
    ValidationError,
)
from docir.platform.filesystem import markdown_format
from docir.platform.filesystem.code_matcher import RepositoryCodeMatcher
from docir.platform.filesystem.markdown_store import MarkdownDocumentFileStore
from docir.platform.filesystem.tag_store import YamlTagFileStore

# A file whose YAML is valid but whose `created`/`updated` is not an ISO date —
# the shape a hand-edit or a foreign file produces.
_MALFORMED = (
    "---\nid: adr-9999\ntitle: Broken\ndescription: d\ntype: decision\n"
    "status: proposed\ncreated: not-a-date\nupdated: not-a-date\n"
    "tags: []\nrelated: []\n---\n\nbody\n"
)


def _doc(**kw: object) -> Document:
    defaults: dict[str, object] = {
        "id": "adr-0001",
        "title": "Auth strategy",
        "description": "How auth works.",
        "type": "decision",
        "status": "proposed",
        "created": date(2026, 1, 1),
        "updated": date(2026, 1, 2),
        "tags": ("auth",),
        "related": (RelatedRef("adr-0002"),),
        "body": "# Heading\n\nSome body.",
    }
    defaults.update(kw)
    return Document(**defaults)  # type: ignore[arg-type]


class TestMarkdownStore:
    def test_write_read_round_trip(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        rel = store.write(_doc())
        assert rel == "decisions/adr-0001-auth-strategy.md"
        loaded = store.read(rel)
        assert loaded.id == "adr-0001"
        assert loaded.title == "Auth strategy"
        assert loaded.tags == ("auth",)
        assert loaded.related == (RelatedRef("adr-0002"),)
        assert loaded.created == date(2026, 1, 1)
        assert "Some body" in loaded.body

    def test_typed_edges_and_stewardship_round_trip(self, tmp_path) -> None:
        # A default-kind edge stays a bare id on disk; a typed edge serializes as
        # a {to, kind} mapping. owner/verified round-trip when set.
        store = MarkdownDocumentFileStore(tmp_path)
        doc = _doc(
            related=(RelatedRef("adr-0002"), RelatedRef("adr-0003", "supersedes")),
            owner="platform-team",
            verified=date(2026, 6, 1),
        )
        rel = store.write(doc)
        raw = (tmp_path / rel).read_text(encoding="utf-8")
        assert "- adr-0002\n" in raw  # bare id for the default kind
        assert "kind: supersedes" in raw  # typed edge as a mapping
        loaded = store.read(rel)
        assert loaded.related == (RelatedRef("adr-0002"), RelatedRef("adr-0003", "supersedes"))
        assert loaded.owner == "platform-team"
        assert loaded.verified == date(2026, 6, 1)

    def test_code_globs_round_trip_and_are_absent_when_empty(self, tmp_path) -> None:
        # The governed globs are frontmatter like any other field, and a
        # document governing nothing carries no `code:` key at all — the same
        # rule owner/verified follow, so files stay minimal (issue-90aea6d1b891).
        store = MarkdownDocumentFileStore(tmp_path)
        rel = store.write(_doc(code=("src/docir/platform/persistence/**", "docs/*.md")))
        raw = (tmp_path / rel).read_text(encoding="utf-8")
        assert "- src/docir/platform/persistence/**\n" in raw
        loaded = store.read(rel)
        # Author order, not sorted: the file is what the human wrote.
        assert loaded.code == ("src/docir/platform/persistence/**", "docs/*.md")

        bare = store.write(_doc(id="adr-0009", code=()))
        assert "code:" not in (tmp_path / bare).read_text(encoding="utf-8")
        assert store.read(bare).code == ()

    def test_archived_flag_persisted(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        rel = store.write(_doc(archived=True))
        assert store.read(rel).archived is True

    def test_path_is_stable_across_title_change(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        rel = store.write(_doc())
        # A later write reuses the stored path even if the title changed.
        rel2 = store.write(_doc(title="Renamed", path=rel))
        assert rel2 == rel
        assert store.read(rel).title == "Renamed"

    def test_read_missing_raises(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        with pytest.raises(DocumentNotFoundError):
            store.read("decisions/nope.md")

    def test_related_mapping_without_target_is_malformed(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        bad = tmp_path / "decisions" / "adr-0001-bad.md"
        bad.parent.mkdir(parents=True)
        bad.write_text(
            "---\nid: adr-0001\ntitle: T\ndescription: d\ntype: decision\n"
            "status: proposed\ncreated: '2026-01-01'\nupdated: '2026-01-01'\n"
            "tags: []\nrelated:\n- kind: supersedes\n---\n\nbody\n",  # no 'to'
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            store.read("decisions/adr-0001-bad.md")

    def test_delete_is_safe_when_missing(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        store.delete("decisions/nope.md")  # no error

    def test_scan_yields_all(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        store.write(_doc())
        store.write(_doc(id="issue-0001", type="issue", related=(), tags=()))
        found = {d.id for d in store.scan()}
        assert found == {"adr-0001", "issue-0001"}

    def test_scan_empty_root(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path / "missing")
        assert list(store.scan()) == []

    def test_read_malformed_frontmatter_raises_validation(self, tmp_path) -> None:
        # F2: a bad date must surface as a clean ValidationError, not a raw
        # ValueError leaking out of the parser.
        store = MarkdownDocumentFileStore(tmp_path)
        bad = tmp_path / "decisions" / "adr-9999-bad.md"
        bad.parent.mkdir(parents=True)
        bad.write_text(_MALFORMED, encoding="utf-8")
        with pytest.raises(ValidationError):
            store.read("decisions/adr-9999-bad.md")

    def test_scan_skips_malformed_and_find_reports_it(self, tmp_path) -> None:
        # F2: one unparseable file must not abort the whole scan; it is reported
        # separately via find_malformed.
        store = MarkdownDocumentFileStore(tmp_path)
        store.write(_doc())  # a valid file
        (tmp_path / "decisions" / "adr-9999-bad.md").write_text(_MALFORMED, encoding="utf-8")
        assert {d.id for d in store.scan()} == {"adr-0001"}  # malformed skipped
        assert any("adr-9999-bad.md" in path for path, _reason in store.find_malformed())


class TestFindMalformedClaim:
    """The by-id miss asks whether a file named for the id fails to parse (issue-1ccfda8b9c1e)."""

    @staticmethod
    def _store(tmp_path: Path) -> MarkdownDocumentFileStore:
        store = MarkdownDocumentFileStore(tmp_path)
        store.write(_doc())  # adr-0001, parses
        (tmp_path / "decisions" / "adr-9999-bad.md").write_text(_MALFORMED, encoding="utf-8")
        (tmp_path / "decisions" / "adr-99999-other.md").write_text(_MALFORMED, encoding="utf-8")
        return store

    def test_it_names_the_claimant_and_the_problem_on_one_line(self, tmp_path) -> None:
        claim = self._store(tmp_path).find_malformed_claim("adr-9999")
        assert claim is not None
        path, problem = claim
        assert path == "decisions/adr-9999-bad.md", "the claimant, not its longer-id neighbour"
        assert "not-a-date" in problem
        assert "malformed frontmatter in" not in problem, "the caller names the path itself"

    def test_a_yaml_error_reads_as_one_located_line(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        text = markdown_format.render(_doc()).replace("title: Auth strategy", 'title: "Auth')
        (tmp_path / "decisions").mkdir()
        (tmp_path / "decisions" / "adr-0001-auth.md").write_text(text, encoding="utf-8")
        claim = store.find_malformed_claim("adr-0001")
        assert claim is not None
        _path, problem = claim
        assert "\n" not in problem
        assert problem.startswith("while scanning a quoted scalar at line ")
        assert "; found unexpected end of stream at line " in problem

    @pytest.mark.parametrize("doc_id", ["adr-0001", "adr-0404", "*", "adr-*", "adr-999"])
    def test_nothing_is_claimed_without_a_broken_file_named_for_the_id(
        self, tmp_path, doc_id: str
    ) -> None:
        """A file that parses is not a claimant; nor is a prefix of a longer id,
        and an id spelling glob syntax matches by name, not as a pattern."""
        assert self._store(tmp_path).find_malformed_claim(doc_id) is None

    def test_a_missing_root_claims_nothing(self, tmp_path) -> None:
        assert MarkdownDocumentFileStore(tmp_path / "missing").find_malformed_claim("x") is None


class TestSurvey:
    """`check` reads the corpus once through `survey`; it must answer what the three scans do."""

    def test_it_answers_exactly_what_the_three_scans_answer(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        store.write(_doc())
        # A second file claiming the same id — what a branch merge leaves behind.
        (tmp_path / "decisions" / "adr-0001-copy.md").write_text(
            markdown_format.render(_doc(title="Copy")), encoding="utf-8"
        )
        (tmp_path / "decisions" / "adr-9999-bad.md").write_text(_MALFORMED, encoding="utf-8")
        (tmp_path / "decisions" / "adr-0003-repeats.md").write_text(
            "---\nid: adr-0003\ntitle: Repeats\ndescription: d\ntype: decision\n"
            "status: proposed\ncreated: 2026-01-01\nupdated: 2026-01-01\n"
            "tags: [auth, auth]\nrelated: []\n---\n\nbody\n",
            encoding="utf-8",
        )

        survey = store.survey()

        assert survey.documents == tuple(store.scan())
        assert survey.malformed == tuple(store.find_malformed())
        assert survey.repeated == tuple(store.find_repeated_entries())
        # Which items, not just that the two sides agree: an empty corpus agrees too.
        assert sorted(d.id for d in survey.documents) == ["adr-0001", "adr-0001", "adr-0003"]
        assert [path for path, _reason in survey.malformed] == ["decisions/adr-9999-bad.md"]
        assert [(r.doc_id, dict(r.repeats)) for r in survey.repeated] == [
            ("adr-0003", {"tags": ("auth",)})
        ]


class TestRelocate:
    """The paired write for a retype (adr-f8cce745d0d5)."""

    def test_it_moves_the_file_and_keeps_the_filename(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        original = store.write(_doc())
        moved = store.relocate(_doc(type="product_decision"), from_path=original)
        assert moved == "product_decisions/adr-0001-auth-strategy.md"
        assert (tmp_path / moved).exists()
        assert not (tmp_path / original).exists()
        assert store.read(moved).type == "product_decision"

    def test_the_vacated_directory_goes_with_the_last_document(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        original = store.write(_doc())
        store.relocate(_doc(type="product_decision"), from_path=original)
        assert not (tmp_path / "decisions").exists()

    def test_a_directory_with_documents_left_in_it_stays(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        original = store.write(_doc())
        store.write(_doc(id="adr-0002", title="Second"))
        store.relocate(_doc(type="product_decision"), from_path=original)
        assert (tmp_path / "decisions").is_dir()

    def test_the_docs_root_itself_is_never_pruned(self, tmp_path) -> None:
        # A document written at the root has no type directory to vacate, and
        # rmdir'ing the store's docs root would take the whole corpus with it.
        store = MarkdownDocumentFileStore(tmp_path)
        (tmp_path / "adr-0001-loose.md").write_text(
            markdown_format.render(_doc()),
            encoding="utf-8",
        )
        store.relocate(_doc(type="product_decision"), from_path="adr-0001-loose.md")
        assert tmp_path.is_dir()

    def test_an_occupied_destination_is_refused(self, tmp_path) -> None:
        # Same guard as `create=True`: the filename opens with the id, so
        # something else already claims it there and overwriting would drop that
        # document from every read path.
        store = MarkdownDocumentFileStore(tmp_path)
        original = store.write(_doc())
        store.write(_doc(type="product_decision"))
        with pytest.raises(DuplicateDocumentIdError):
            store.relocate(_doc(type="product_decision"), from_path=original)
        assert (tmp_path / original).exists()  # the source is left intact

    def test_relocating_onto_itself_is_a_plain_write(self, tmp_path) -> None:
        store = MarkdownDocumentFileStore(tmp_path)
        original = store.write(_doc())
        same = store.relocate(_doc(title="Retitled"), from_path=original)
        assert same == original
        assert store.read(same).title == "Retitled"


class TestTagFileStore:
    def test_write_and_load(self, tmp_path) -> None:
        path = tmp_path / "tags.yaml"
        store = YamlTagFileStore(path)
        store.write([Tag("auth", "Auth."), Tag("api", "API.")])
        loaded = {t.key: t.description for t in store.load()}
        assert loaded == {"auth": "Auth.", "api": "API."}

    def test_load_missing_returns_empty(self, tmp_path) -> None:
        assert YamlTagFileStore(tmp_path / "none.yaml").load() == []

    def test_load_non_mapping_returns_empty(self, tmp_path) -> None:
        path = tmp_path / "tags.yaml"
        path.write_text("- a\n- b\n")
        assert YamlTagFileStore(path).load() == []


class TestCodeFingerprint:
    """`RepositoryCodeMatcher.fingerprint` — the evidence behind `--verified`.

    Unit-level because the interesting cases are ones the integration tests
    cannot reach without a hostile filesystem: an unreadable file, a glob the
    engine refuses, a pattern that reaches into `.git`.
    """

    def _tree(self, root: Path) -> RepositoryCodeMatcher:
        (root / "src" / "auth").mkdir(parents=True)
        (root / "src" / "auth" / "login.py").write_text("a\n", encoding="utf-8")
        (root / "src" / "auth" / "mfa.py").write_text("b\n", encoding="utf-8")
        return RepositoryCodeMatcher(root)

    def test_it_is_stable_and_moves_only_when_the_content_does(self, tmp_path: Path) -> None:
        matcher = self._tree(tmp_path)
        first = matcher.fingerprint("src/auth/**")
        assert first is not None
        assert matcher.fingerprint("src/auth/**") == first
        (tmp_path / "src" / "auth" / "login.py").write_text("edited\n", encoding="utf-8")
        assert matcher.fingerprint("src/auth/**") != first

    def test_a_file_several_levels_down_still_moves_the_digest(self, tmp_path: Path) -> None:
        # Each subtree is walked once and pruned as it goes; a walk that stopped
        # descending would digest the top level and call the rest unchanged.
        matcher = self._tree(tmp_path)
        deep = tmp_path / "src" / "auth" / "providers" / "oidc" / "claims.py"
        deep.parent.mkdir(parents=True)
        deep.write_text("a\n", encoding="utf-8")
        before = matcher.fingerprint("src/auth/**")
        deep.write_text("edited\n", encoding="utf-8")
        assert matcher.fingerprint("src/auth/**") != before

    def test_a_sibling_sharing_a_name_prefix_is_its_own_subtree(self, tmp_path: Path) -> None:
        # Everything under an expanded directory is skipped as already reached.
        # `pkg2` is not under `pkg` — a prefix test without the separator says
        # it is, and its files would silently leave the digest.
        for name in ("pkg", "pkg2"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "mod.py").write_text("a\n", encoding="utf-8")
        matcher = RepositoryCodeMatcher(tmp_path)
        before = matcher.fingerprint("pkg*")
        (tmp_path / "pkg2" / "mod.py").write_text("edited\n", encoding="utf-8")
        assert matcher.fingerprint("pkg*") != before

    def test_a_directory_glob_reaches_the_files_inside_it(self, tmp_path: Path) -> None:
        # `**` yields directories, not files. Without the expansion the most
        # natural way to write a pattern would digest nothing and silently
        # record no evidence at all.
        matcher = self._tree(tmp_path)
        assert matcher.fingerprint("src/auth/**") == matcher.fingerprint("src/auth")

    def test_renaming_a_file_registers_even_though_the_bytes_are_the_same(
        self, tmp_path: Path
    ) -> None:
        matcher = self._tree(tmp_path)
        before = matcher.fingerprint("src/auth/**")
        (tmp_path / "src" / "auth" / "mfa.py").rename(tmp_path / "src" / "auth" / "totp.py")
        assert matcher.fingerprint("src/auth/**") != before

    def test_git_internals_are_never_part_of_the_answer(self, tmp_path: Path) -> None:
        # `.git` rewrites itself on operations that touch no source line, so a
        # broad pattern reaching it would report the code as changed after a
        # checkout, a fetch, or a commit of something else entirely.
        matcher = self._tree(tmp_path)
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        before = matcher.fingerprint("**")
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
        assert matcher.fingerprint("**") == before

    def test_bytecode_caches_are_never_part_of_the_answer(self, tmp_path: Path) -> None:
        """The defect this was found by: a `**` glob over a Python package.

        Of the 39 files `src/docir/modules/publishing/**` matched in this
        repository, 19 were `.pyc` — so half the digest was bytecode that moves
        on any interpreter run and differs on a teammate's machine, reporting
        drift against a baseline nobody had diverged from.
        """
        matcher = self._tree(tmp_path)
        cache = tmp_path / "src" / "auth" / "__pycache__"
        cache.mkdir()
        (cache / "mfa.cpython-312.pyc").write_bytes(b"\x00compiled\x00")
        before = matcher.fingerprint("src/auth/**")
        (cache / "mfa.cpython-312.pyc").write_bytes(b"\x00recompiled\x00")
        (cache / "totp.cpython-313.pyc").write_bytes(b"\x00another interpreter\x00")
        assert matcher.fingerprint("src/auth/**") == before

        # And the source beside it is still watched — the skip is a directory
        # rule, not a reason to stop reading the package.
        (tmp_path / "src" / "auth" / "mfa.py").write_text("changed\n", encoding="utf-8")
        assert matcher.fingerprint("src/auth/**") != before

    @pytest.mark.parametrize(
        ("pattern", "because"),
        [
            ("src/nothing/**", "matches nothing, so there is nothing to compare later"),
            ("/absolute/path", "the glob engine refuses it, as Tier 0 already does"),
        ],
    )
    def test_an_unresolvable_pattern_is_unknown_not_empty(
        self, tmp_path: Path, pattern: str, because: str
    ) -> None:
        assert self._tree(tmp_path).fingerprint(pattern) is None

    def test_an_unreadable_file_makes_the_whole_answer_unknown(self, tmp_path: Path) -> None:
        # A digest over the part that could be read would compare a subset
        # against a full set and call the difference a change.
        matcher = self._tree(tmp_path)
        locked = tmp_path / "src" / "auth" / "login.py"
        locked.chmod(0o000)
        try:
            if os.access(locked, os.R_OK):  # pragma: no cover - running as root
                pytest.skip("filesystem permissions are not enforced for this user")
            assert matcher.fingerprint("src/auth/**") is None
        finally:
            locked.chmod(0o644)


class TestTheRepositorysOwnIgnoreFiles:
    """A glob hashes what the repository tracks (guards issue-ec3819b1f13c).

    The skip set in `code_matcher` is five directory names, every one of them
    Python or git, while the same argument applies to every language's build
    output — `bin/` and `obj/` for .NET, `target/`, `dist/`, `build/`. So one
    compile drifted every `src/**`-style glob at once, and the finding was
    indistinguishable from a real one.
    """

    def _repo(self, root: Path, ignore: str) -> RepositoryCodeMatcher:
        (root / ".gitignore").write_text(ignore, encoding="utf-8")
        (root / "src" / "bin").mkdir(parents=True)
        (root / "src" / "keep.py").write_text("tracked\n", encoding="utf-8")
        (root / "src" / "bin" / "out.o").write_text("built\n", encoding="utf-8")
        return RepositoryCodeMatcher(root)

    def test_a_rebuild_does_not_move_the_digest(self, tmp_path: Path) -> None:
        matcher = self._repo(tmp_path, "bin/\n")
        before = matcher.fingerprint("src/**")

        (tmp_path / "src" / "bin" / "out.o").write_text("built again\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") == before

    def test_the_same_matcher_reads_an_edited_ignore_file(self, tmp_path: Path) -> None:
        # Every other test here asks a *fresh* matcher the second question,
        # which is how one that read `.gitignore` once and kept it passed them
        # all while the daemon — one matcher for its whole life — answered from
        # rules somebody had since changed (issue-3a505835cd7e).
        matcher = self._repo(tmp_path, "")
        before = matcher.fingerprint("src/**")

        (tmp_path / ".gitignore").write_text("bin/\n", encoding="utf-8")

        after = matcher.fingerprint("src/**")
        assert after != before
        assert after == RepositoryCodeMatcher(tmp_path).fingerprint("src/**")

    def test_an_edit_to_tracked_source_still_does(self, tmp_path: Path) -> None:
        # The half that makes the test above mean something: a matcher that
        # ignored everything would pass it and detect nothing.
        matcher = self._repo(tmp_path, "bin/\n")
        before = matcher.fingerprint("src/**")

        (tmp_path / "src" / "keep.py").write_text("tracked, edited\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") != before

    def test_a_glob_reaching_only_ignored_files_is_honoured(self, tmp_path: Path) -> None:
        """The other half of the rule (guards GitHub #24).

        `.gitignore` drops files from a glob that reaches something else; a glob
        that reaches *nothing* else is a deliberate statement about a path
        somebody wrote by hand — a vendored clone, a shallow submodule, a
        mirrored upstream — and erasing it costs the document its invalidation
        with no signal but `unmatched-code`, which reads as "the pattern is
        wrong".
        """
        matcher = self._repo(tmp_path, "bin/\n")
        assert matcher.matches("src/**") is True
        assert matcher.matches("src/bin/**") is True
        assert matcher.fingerprint("src/bin/**") is not None

    def test_an_honoured_ignored_glob_still_reports_its_own_edits(self, tmp_path: Path) -> None:
        # The half that makes the test above mean something: a matcher that
        # returned a constant would pass it and watch nothing.
        matcher = self._repo(tmp_path, "bin/\n")
        before = matcher.fingerprint("src/bin/**")

        (tmp_path / "src" / "bin" / "out.o").write_text("built again\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/bin/**") != before

    def test_the_floor_is_absolute_on_both_passes(self, tmp_path: Path) -> None:
        """An all-ignored glob is re-admitted; an all-generated one never is.

        Without this the second pass is issue-68df009b4e43 through a new door:
        `src/**/__pycache__/**` reaches nothing but bytecode, finds nothing on
        the first pass, and would hash it on the second.
        """
        matcher = self._repo(tmp_path, "bin/\n")
        cache = tmp_path / "src" / "__pycache__"
        cache.mkdir()
        (cache / "keep.cpython-312.pyc").write_bytes(b"\x00bytecode")

        assert matcher.matches("src/__pycache__/**") is False
        assert matcher.fingerprint("src/__pycache__/**") is None

    def test_an_ignored_file_beside_tracked_source_is_still_dropped(self, tmp_path: Path) -> None:
        """The first pass is unchanged, which is what keeps issue-ec3819b1f13c fixed.

        Stated as a digest comparison rather than as a count, because the
        regression this guards against is the second pass running when it
        should not: a `src/**` whose digest includes `src/bin/out.o` moves on
        every compile again.
        """
        matcher = self._repo(tmp_path, "bin/\n")
        both = matcher.fingerprint("src/**")

        (tmp_path / "src" / "bin").rename(tmp_path / "src" / "bin-gone")
        (tmp_path / ".gitignore").write_text("bin-gone/\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") == both

    def test_a_negated_rule_re_includes_what_it_names(self, tmp_path: Path) -> None:
        # `!` is a real rule and has to work, which is why this parses the file
        # rather than treating each line as a name to skip.
        matcher = self._repo(tmp_path, "*.o\n!src/bin/out.o\n")
        before = matcher.fingerprint("src/**")

        (tmp_path / "src" / "bin" / "out.o").write_text("built again\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") != before

    def test_a_negation_cannot_resurrect_a_file_under_an_excluded_directory(
        self, tmp_path: Path
    ) -> None:
        """git's rule, and the one easiest to implement the wrong way round.

        git never descends into an excluded directory, so it never reads the
        rule that would bring a file back. Taken from `git check-ignore` rather
        than from the manual page::

            $ printf 'bin/\\n!src/bin/out.o\\n' > .gitignore
            $ git check-ignore -q src/bin/out.o && echo IGNORED
            IGNORED

        A per-file matcher gets this backwards, reports the file as re-included
        and hashes a build artifact — which is the whole defect, arrived at
        through the fix for it.
        """
        matcher = self._repo(tmp_path, "bin/\n!src/bin/out.o\n")
        before = matcher.fingerprint("src/**")

        (tmp_path / "src" / "bin" / "out.o").write_text("built again\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") == before

    def test_a_nested_ignore_file_applies_below_itself(self, tmp_path: Path) -> None:
        matcher = self._repo(tmp_path, "")
        (tmp_path / "src" / ".gitignore").write_text("*.o\n", encoding="utf-8")
        before = matcher.fingerprint("src/**")

        (tmp_path / "src" / "bin" / "out.o").write_text("built again\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") == before

    def test_a_tree_with_no_ignore_file_behaves_as_before(self, tmp_path: Path) -> None:
        # docir does not require a git repository, and a store in a plain
        # directory must keep hashing everything it finds.
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "a.py").write_text("a\n", encoding="utf-8")
        matcher = RepositoryCodeMatcher(tmp_path)
        before = matcher.fingerprint("src/**")

        (tmp_path / "src" / "a.py").write_text("b\n", encoding="utf-8")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") != before

    def test_the_skip_set_holds_even_where_the_repository_un_ignores_it(
        self, tmp_path: Path
    ) -> None:
        # The floor: `.gitignore` can say `!__pycache__/`, and a digest half
        # made of bytecode is still one that moves on a teammate's machine.
        matcher = self._repo(tmp_path, "bin/\n!__pycache__/\n")
        cache = tmp_path / "src" / "__pycache__"
        cache.mkdir()
        (cache / "keep.cpython-312.pyc").write_bytes(b"\x00")
        before = matcher.fingerprint("src/**")

        (cache / "keep.cpython-312.pyc").write_bytes(b"\x01")

        assert RepositoryCodeMatcher(tmp_path).fingerprint("src/**") == before
