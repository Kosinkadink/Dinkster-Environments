from __future__ import annotations

import hashlib
import io
import json
import sys
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import blake3
import pytest
from botocore.exceptions import ClientError
from conftest import channel_json, read_channel

import retention
import signed_retention
from retention import publication_lock, select_publications
from signed_retention import apply, plan


@pytest.fixture
def publications() -> list[dict]:
    engines = [
        {
            "path": f"engine/build-{number}",
            "identity": f"sha256:{number:064x}",
            "tag": f"main-build-{number}",
            "variant": None,
            "label": None,
            "version": f"1.0.0.dev{20 - number}",
            "publishedAt": f"2026-10-{number + 1:02d}T00:00:00Z",
            "complete": True,
            "thirdPartyWheels": False,
        }
        for number in range(6)
    ]
    engines[1]["tag"] = "v1.0.0"
    engines[4]["thirdPartyWheels"] = True
    bases = [
        {
            "path": f"base/{variant}/{number:064x}",
            "identity": f"sha256:{number:064x}",
            "tag": f"base-{variant}-{number:064x}",
            "variant": variant,
            "label": None,
            "version": None,
            "publishedAt": f"2026-10-{number + 1:02d}T00:00:00Z",
            "publicationOrder": number,
            "complete": True,
            "thirdPartyWheels": False,
        }
        for variant in ("linux-cpu", "win-cpu")
        for number in range(4)
    ]
    return engines + bases


@pytest.fixture
def channel(publications: list[dict]) -> dict:
    def reference(entry: dict, field: str) -> dict:
        return {
            field: entry["identity"],
            "locations": [
                {
                    "type": "mirror",
                    "path": entry["path"]
                    + (
                        "/release-manifest.json"
                        if field == "release"
                        else "/manifest.json"
                    ),
                }
            ],
        }

    return {
        "format": "dinkster.channel/1",
        "engine": reference(publications[0], "release"),
        "base": {
            variant: reference(
                next(
                    entry
                    for entry in publications
                    if entry["variant"] == variant
                    and entry["identity"] == f"sha256:{3:064x}"
                ),
                "id",
            )
            for variant in ("linux-cpu", "win-cpu")
        },
    }


def test_keep_set_protects_channel_stable_and_newest_without_bundled_dependencies(
    publications: list[dict],
    channel: dict,
) -> None:
    selection = select_publications(
        publications,
        [channel],
        engine_count=2,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )
    assert set(selection["keep"]) == {
        "engine/build-0",
        "engine/build-1",
        "engine/build-5",
        *(
            f"base/{variant}/{number:064x}"
            for variant in ("linux-cpu", "win-cpu")
            for number in (2, 3)
        ),
    }
    channel["engine"]["release"] = publications[4]["identity"]
    channel["engine"]["locations"][0]["path"] = (
        publications[4]["path"] + "/release-manifest.json"
    )
    assert (
        "engine/build-4"
        in select_publications(publications, [channel], engine_count=0, predecessors=0)[
            "keep"
        ]
    )


def test_labelled_alias_never_counts_as_a_predecessor_or_removes_a_channel_path(
    publications: list[dict],
    channel: dict,
) -> None:
    for number in (2, 3):
        original = next(
            entry
            for entry in publications
            if entry["path"] == f"base/linux-cpu/{number:064x}"
        )
        alias = {
            **original,
            "label": f"label-{number}",
            "path": f"base/linux-cpu/label-{number}",
            "tag": f"base-linux-cpu-label-{number}",
            "publishedAt": f"2026-11-{6 - number:02d}T00:00:00Z",
            "publicationOrder": 6 - number,
        }
        publications.append(alias)
    selection = select_publications(
        publications,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )
    kept = selection["keep"]
    assert f"base/linux-cpu/{3:064x}" in kept
    assert "base/linux-cpu/label-3" in kept
    assert "base/linux-cpu/label-2" in kept
    assert f"base/linux-cpu/{2:064x}" in kept
    channel["base"]["linux-cpu"]["locations"][0]["path"] = (
        "base/linux-cpu/label-3/manifest.json"
    )
    kept = select_publications(
        publications,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )["keep"]
    assert f"base/linux-cpu/{3:064x}" in kept
    selection = select_publications(
        publications,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
        verified_aliases=frozenset({"base/linux-cpu/label-3"}),
    )
    kept = selection["keep"]
    assert f"base/linux-cpu/{3:064x}" not in kept
    assert "base/linux-cpu/label-2" in kept
    details = selection["baseVariants"]["linux-cpu"]
    assert details["targets"] == ["base/linux-cpu/label-3"]
    assert details["previous"] == ["base/linux-cpu/label-2"]
    assert details["pending"] == []
    assert details["aliases"] == [
        {
            "identity": f"sha256:{number:064x}",
            "paths": [
                f"base/linux-cpu/{number:064x}",
                f"base/linux-cpu/label-{number}",
            ],
            "publicationOrder": number,
            "retainedPaths": (
                [f"base/linux-cpu/{number:064x}", f"base/linux-cpu/label-{number}"]
                if number == 2
                else ["base/linux-cpu/label-3"]
            ),
            "deletablePaths": [f"base/linux-cpu/{3:064x}"] if number == 3 else [],
        }
        for number in (2, 3)
    ]
    selection = select_publications(
        publications,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
        verified_aliases=frozenset(
            {"base/linux-cpu/label-2", "base/linux-cpu/label-3"}
        ),
    )
    assert f"base/linux-cpu/{2:064x}" not in selection["keep"]
    assert "base/linux-cpu/label-2" in selection["keep"]


def test_pending_bases_survive_until_channel_advances(
    publications: list[dict],
    channel: dict,
) -> None:
    reference = channel["base"]["linux-cpu"]
    reference["id"] = f"sha256:{1:064x}"
    reference["locations"][0]["path"] = f"base/linux-cpu/{1:064x}/manifest.json"
    for entry in publications:
        if entry["variant"] is not None:
            entry["publishedAt"] = "2026-11-01T00:00:00Z"
    selection = select_publications(
        list(reversed(publications)),
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )
    assert selection["baseVariants"]["linux-cpu"] == {
        "targets": [f"base/linux-cpu/{1:064x}"],
        "previous": [f"base/linux-cpu/{0:064x}"],
        "pending": [f"base/linux-cpu/{2:064x}", f"base/linux-cpu/{3:064x}"],
        "aliases": [],
    }
    assert all(
        f"base/linux-cpu/{number:064x}" in selection["keep"] for number in range(4)
    )
    reference["id"] = f"sha256:{3:064x}"
    reference["locations"][0]["path"] = f"base/linux-cpu/{3:064x}/manifest.json"
    selection = select_publications(
        publications,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )
    assert selection["baseVariants"]["linux-cpu"]["previous"] == [
        f"base/linux-cpu/{2:064x}"
    ]
    assert selection["baseVariants"]["linux-cpu"]["pending"] == []
    assert f"base/linux-cpu/{0:064x}" not in selection["keep"]
    assert f"base/linux-cpu/{1:064x}" not in selection["keep"]


def test_shared_engine_tag_cannot_remove_a_retained_publication(
    publications: list[dict], channel: dict
) -> None:
    publications[2]["tag"] = publications[5]["tag"]
    selection = select_publications(
        publications,
        [channel],
        engine_count=1,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )
    assert "engine/build-2" in selection["keep"]
    assert selection["sharedTags"] == {
        "main-build-5": ["engine/build-2", "engine/build-5"]
    }
    publications[4]["tag"] = publications[5]["tag"]
    selection = select_publications(
        publications,
        [channel],
        engine_count=2,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
    )
    assert "engine/build-3" in selection["keep"]
    assert "engine/build-4" in selection["keep"]
    assert "engine/build-5" in selection["keep"]


@pytest.mark.parametrize("damage", ["absent", "identity", "incomplete", "no-channels"])
def test_invalid_channel_refuses_retention(
    publications: list[dict],
    channel: dict,
    damage: str,
) -> None:
    channel = deepcopy(channel)
    if damage == "absent":
        channel["base"]["win-cpu"]["locations"][0]["path"] = (
            "base/win-cpu/absent/manifest.json"
        )
    elif damage == "identity":
        channel["engine"]["release"] = "sha256:" + "f" * 64
    elif damage == "incomplete":
        publications[0]["complete"] = False
    with pytest.raises(ValueError, match="Channel target|No channels"):
        select_publications(
            publications,
            [] if damage == "no-channels" else [channel],
            engine_count=10,
            predecessors=1,
            now=datetime(2026, 10, 4, tzinfo=UTC),
        )


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("old_naming", [False, True])
def test_predecessor_expires_seven_days_after_successor_not_alias_upload(
    publications, channel, offset, old_naming
):
    now = datetime(2026, 10, 11, tzinfo=UTC) + timedelta(seconds=offset)
    current = next(
        row for row in publications if row["path"] == f"base/linux-cpu/{3:064x}"
    )
    alias = {
        **current,
        "path": "base/linux-cpu/new-label",
        "label": "new-label",
        "tag": "base-linux-cpu-new-label",
        "publishedAt": "2026-10-10T00:00:00Z",
    }
    publications.append(alias)
    windows = next(
        row for row in publications if row["path"] == f"base/win-cpu/{3:064x}"
    )
    windows["publishedAt"] = "2026-10-05T00:00:00Z"
    selection = select_publications(
        publications,
        [channel],
        engine_count=0,
        predecessors=1,
        now=now,
        verified_aliases=frozenset({alias["path"]}),
        old_naming=old_naming,
    )
    assert (f"base/linux-cpu/{2:064x}" in selection["keep"]) is (offset < 0)
    assert f"base/win-cpu/{2:064x}" in selection["keep"]
    assert current["path"] in selection["keep"] and windows["path"] in selection["keep"]
    assert alias["path"] in selection["keep"]


def test_retired_base_paths_override_only_predecessor_grace(publications, channel):
    old_paths = [
        "base/linux-cpu/2026-11-03-py3.14.10-torch2.14.1-ccccae9e",
        "base/linux-nvidia/2026-11-03-py3.14.10-torch2.14.1-cu132-8dcb0b8e",
        "base/mac-arm64/2026-11-03-py3.14.10-torch2.14.1-99dd4deb",
        "base/win-cpu/2026-11-03-py3.14.10-torch2.14.1-5398d731",
        "base/win-nvidia/2026-11-03-py3.14.10-torch2.14.1-cu132-6702d1ac",
        "base/win-nvidia-cu126/2026-11-03-py3.14.10-torch2.14.1-cu126-50edf2ee",
    ]
    entries = [row for row in publications if row["variant"] is None]
    channel["base"] = {}
    for number, path in enumerate(old_paths, 10):
        variant = path.split("/")[1]
        for generation in (0, 1):
            identity = f"sha256:{number * 2 + generation:064x}"
            target = path if generation == 0 else f"base/{variant}/2026-11-12-current"
            entries.append(
                {
                    "path": target,
                    "identity": identity,
                    "variant": variant,
                    "tag": "base-" + target.removeprefix("base/").replace("/", "-"),
                    "label": target.rsplit("/", 1)[1],
                    "version": None,
                    "publishedAt": f"2026-11-{11 + generation:02d}T00:00:00Z",
                    "publicationOrder": generation,
                    "complete": True,
                    "thirdPartyWheels": False,
                }
            )
        channel["base"][variant] = {
            "id": identity,
            "locations": [{"type": "mirror", "path": target + "/manifest.json"}],
        }
    selection = select_publications(
        entries,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 11, 13, tzinfo=UTC),
    )
    assert not set(old_paths) & set(selection["keep"])
    assert all(
        row["locations"][0]["path"].removesuffix("/manifest.json") in selection["keep"]
        for row in channel["base"].values()
    )
    entries[6]["complete"] = False
    selection = select_publications(
        entries,
        [channel],
        engine_count=0,
        predecessors=1,
        pinned_paths=frozenset({old_paths[1]}),
        now=datetime(2026, 11, 13, tzinfo=UTC),
    )
    assert old_paths[0] in selection["keep"] and old_paths[1] in selection["keep"]
    channel["base"]["win-cpu"] = {
        "id": entries[12]["identity"],
        "locations": [{"type": "mirror", "path": old_paths[3] + "/manifest.json"}],
    }
    selection = select_publications(
        entries,
        [channel],
        engine_count=0,
        predecessors=1,
        now=datetime(2026, 11, 13, tzinfo=UTC),
    )
    assert old_paths[3] in selection["keep"]


class MemoryBucket:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.fail_delete = False
        self.fail_put: str | None = None
        self.writes = 0
        self.listed_bytes = 0

    def get_paginator(self, operation):
        return self

    def paginate(self, **kwargs):
        self.listed_bytes = sum(len(data) for data in self.data.values())
        rows = [
            {
                "Key": key,
                "Size": len(data),
                "ETag": hashlib.sha256(data).hexdigest(),
                "LastModified": datetime(2026, 11, 3, tzinfo=UTC),
            }
            for key, data in self.data.items()
        ]
        return [{"Contents": rows[:2]}, {"Contents": rows[2:]}]

    def get_object(self, *, Key, **kwargs):
        if Key not in self.data:
            raise ClientError(
                {"ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject"
            )
        return {
            "Body": io.BytesIO(self.data[Key]),
            "ETag": hashlib.sha256(self.data[Key]).hexdigest(),
        }

    def put_object(self, *, Key, Body, IfMatch=None, IfNoneMatch=None, **kwargs):
        if Key == self.fail_put:
            self.fail_put = None
            raise RuntimeError("Index write failed")
        existing = self.data.get(Key)
        if (IfNoneMatch == "*" and existing is not None) or (
            IfMatch is not None
            and (existing is None or hashlib.sha256(existing).hexdigest() != IfMatch)
        ):
            raise ClientError(
                {"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject"
            )
        self.writes += 1
        self.data[Key] = Body
        return {"ETag": hashlib.sha256(Body).hexdigest()}

    def delete_objects(self, *, Delete, **kwargs):
        for row in Delete["Objects"]:
            self.delete_object(Key=row["Key"])
            if self.fail_delete:
                self.fail_delete = False
                return {"Errors": [{"Code": "InternalError"}]}
        return {}

    def delete_object(self, *, Key, **kwargs):
        self.writes += 1
        self.data.pop(Key, None)


@pytest.fixture
def retention_store(monkeypatch):
    bucket = MemoryBucket()
    monkeypatch.setattr(retention, "consumer_pins", lambda: {"sources": {}, "pins": []})
    paths = []
    for version, commit in (("1.0.0.dev1", "a" * 40), ("1.0.0", "b" * 40)):
        manifest = {
            "repository": "Kosinkadink/Dinkster",
            "version": version,
            "commit": commit,
            "tag": "v1.0.0" if version == "1.0.0" else "main-" + commit,
            "workspaceWheels": ["engine.whl"],
            "artifacts": [{"name": "engine.whl", "size": 7}],
        }
        data = json.dumps(manifest).encode()
        path = "engine/" + hashlib.sha256(data).hexdigest()
        bucket.data[path + "/release-manifest.json"] = data
        bucket.data[path + "/engine.whl"] = b"payload"
        bucket.data[path + "/SHA256SUMS"] = b"checksums"
        paths.append(path)
    channel = {
        "format": "dinkster.channel/1",
        "engine": {
            "release": "sha256:" + paths[1].split("/")[1],
            "locations": [
                {"type": "mirror", "path": paths[1] + "/release-manifest.json"}
            ],
        },
        "base": {},
    }
    bucket.data["channels/nightly.json"] = channel_json(channel)
    bucket.data["engine/index.json"] = json.dumps(
        [{"path": path} for path in reversed(paths)]
    ).encode()
    bucket.data["engine/unknown/file.bin"] = b"unclassified"
    tag = "main-" + "a" * 40
    release = {"id": 7, "tag_name": tag, "draft": False, "prerelease": True}
    github = {"release": release, "tag": {"type": "commit", "sha": "a" * 40}}

    def releases(repository):
        return [github["release"]] if github["release"] is not None else []

    def read_api(args, **kwargs):
        if "/git/tags/" in args[-1]:
            return json.dumps({"object": {"type": "commit", "sha": "a" * 40}})
        return json.dumps(
            [{"ref": "refs/tags/" + tag, "object": github["tag"]}]
            if github["tag"] is not None
            else []
        )

    def delete_api(args, **kwargs):
        if "/releases/" in args[-1]:
            github["release"] = None
        else:
            github["tag"] = None

    monkeypatch.setattr(retention, "github_releases", releases)
    monkeypatch.setattr(retention.subprocess, "check_output", read_api)
    monkeypatch.setattr(retention.subprocess, "run", delete_api)
    monkeypatch.setenv("GITHUB_REPOSITORY", "Kosinkadink/Dinkster")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    policy = {
        "engineMainReleases": 0,
        "engineDeletionEnabled": True,
        "basePredecessors": 1,
        "verifiedAliasPaths": [],
        "deletionApproval": "https://github.com/Kosinkadink/comfy-vibe-station/issues/623#issuecomment-1",
        "dryRunListing": "https://github.com/Kosinkadink/comfy-vibe-station/issues/623#issuecomment-2",
    }
    return bucket, policy, paths, github


@pytest.mark.parametrize(
    "requirement,retain_old",
    [(">=1.0.0.dev0,<1.0.0.dev2", True), (">=1.0.0.dev0,<2", False)],
)
def test_published_range_keeps_a_surviving_match_not_every_compatible_release(
    retention_store, monkeypatch, requirement, retain_old
):
    bucket, policy, paths, github = retention_store
    monkeypatch.setattr(
        retention,
        "github_releases",
        lambda repository: [
            github["release"],
            {"id": 8, "tag_name": "v1.0.0", "draft": False, "prerelease": False},
        ],
    )
    monkeypatch.setattr(
        retention,
        "consumer_pins",
        lambda: {
            "sources": {},
            "pins": [
                {
                    "consumer": "dinkster-old@0.1",
                    "repository": "Kosinkadink/Dinkster",
                    "engine": requirement,
                }
            ],
        },
    )
    report = plan(bucket, "bucket", policy)
    assert (paths[0] in report["keep"]) == retain_old
    assert (paths[0] in {row["path"] for row in report["delete"]}) != retain_old
    assert report["unresolvedConsumerPins"] == []


@pytest.mark.parametrize("has_manifest", [False, True])
def test_authenticated_plan_is_read_only_and_lists_unknown_directories(
    retention_store, has_manifest
):
    bucket, policy, paths, _ = retention_store
    manifest = b'{"frontend":{"version":"0.1.1.dev3"}}\n'
    if has_manifest:
        bucket.data["engine/unknown/pending-manifest.json"] = manifest
    before = deepcopy(bucket.data)
    report = plan(bucket, "bucket", policy)
    assert bucket.data == before
    assert bucket.writes == 0
    assert [row["path"] for row in report["delete"]] == [paths[0]]
    if not has_manifest:
        assert report["keep"] == sorted([paths[1], "engine/unknown"])
        assert report["unclassifiedDirectories"] == []
        assert report["unclassifiedDirectoryEvidence"] == {}
        assert report["retainedIncompletePublications"] == [
            {
                "path": "engine/unknown",
                "scope": "incomplete",
                "size": len(b"unclassified"),
                "objects": [
                    {
                        "key": "engine/unknown/file.bin",
                        "size": len(b"unclassified"),
                        "sha256": hashlib.sha256(b"unclassified").hexdigest(),
                    }
                ],
            }
        ]
        return
    assert report["keep"] == [paths[1]]
    assert report["retainedIncompletePublications"] == []
    assert report["unclassifiedDirectories"] == ["engine/unknown"]
    assert report["unclassifiedDirectoryEvidence"] == {
        "engine/unknown": [
            {
                "key": "engine/unknown/file.bin",
                "size": len(b"unclassified"),
                "sha256": hashlib.sha256(b"unclassified").hexdigest(),
            },
            {
                "key": "engine/unknown/pending-manifest.json",
                "size": len(manifest),
                "sha256": hashlib.sha256(manifest).hexdigest(),
                "manifest": manifest.decode(),
            },
        ]
    }
    assert report["reclaimedBytes"] == sum(
        len(data) for key, data in before.items() if key.startswith(paths[0] + "/")
    )


@pytest.mark.parametrize(
    "change",
    [
        None,
        "object",
        "manifest",
        "index",
        "pin",
        "retry",
        "channel",
        "unresolved",
        "new-before-plan",
        "changed-before-plan",
        "missing-approval",
        "wrong-approval",
    ],
)
def test_approved_incomplete_cleanup_changes_only_the_exact_directory(
    retention_store, monkeypatch, change, capsys
):
    bucket, policy, paths, github = retention_store
    path = "engine/ba724c0e9d6db6e0f5c701040132ce482dbf700e74d73fd441c5b5090a54cee5"
    bucket.data[path + "/engine.whl"] = b"old engine"
    bucket.data[path + "/api.whl"] = b"old api"
    bucket.data[path + "-other/file.bin"] = b"another incomplete publication"
    approved = [
        {
            "key": path + "/" + name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        for name, data in (("api.whl", b"old api"), ("engine.whl", b"old engine"))
    ]
    monkeypatch.setattr(
        retention,
        "APPROVED_INCOMPLETE_OBJECTS_SHA256",
        hashlib.sha256(
            json.dumps(approved, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    if change in ("new-before-plan", "changed-before-plan"):
        key = "/new.whl" if change == "new-before-plan" else "/api.whl"
        bucket.data[path + key] = b"not approved"
        before = deepcopy(bucket.data)
        with pytest.raises(ValueError, match="approved object inventory"):
            plan(bucket, "bucket", policy)
        assert bucket.data == before
        return
    monkeypatch.setenv("GITHUB_REPOSITORY", "Kosinkadink/Dinkster-Environments")
    if change == "channel":
        channel = read_channel(bucket.data["channels/nightly.json"])
        channel["engine"]["locations"][0]["path"] = path + "/release-manifest.json"
        bucket.data["channels/nightly.json"] = channel_json(channel)
        before = deepcopy(bucket.data)
        with pytest.raises(ValueError, match="Channel"):
            plan(bucket, "bucket", policy)
        assert bucket.data == before
        return
    if change == "unresolved":
        monkeypatch.setattr(
            retention,
            "consumer_pins",
            lambda: {
                "sources": {},
                "pins": [
                    {
                        "repository": "Kosinkadink/Dinkster",
                        "identity": "sha256:" + path.split("/")[1],
                    }
                ],
            },
        )
        report = plan(bucket, "bucket", policy)
        assert report["approvedIncompleteDeletions"] == []
        assert path in report["keep"]
        before = deepcopy(bucket.data)
        with pytest.raises(ValueError, match="Unresolved"):
            apply(bucket, "bucket", policy, "base", report)
        assert bucket.data == before
        return
    report = plan(bucket, "bucket", policy)
    assert [row["path"] for row in report["approvedIncompleteDeletions"]] == [path]
    policy["approvedIncompleteEngineDeletion"] = (
        "https://github.com/Kosinkadink/comfy-vibe-station/issues/923#issuecomment-6891744766"
    )
    if change in ("missing-approval", "wrong-approval"):
        if change == "missing-approval":
            del policy["approvedIncompleteEngineDeletion"]
        else:
            policy["approvedIncompleteEngineDeletion"] = policy["deletionApproval"]
        before = deepcopy(bucket.data)
        with pytest.raises(ValueError, match="exact approval"):
            apply(bucket, "bucket", policy, "base", report)
        assert all(bucket.data[key] == value for key, value in before.items())
        return
    assert path not in report["keep"]
    assert {row["path"] for row in report["retainedIncompletePublications"]} == {
        "engine/unknown",
        path + "-other",
    }
    if change == "object":
        bucket.data[path + "/engine.whl"] = b"new engine"
    elif change == "manifest":
        bucket.data[path + "/release-manifest.json"] = b"new manifest"
    elif change == "index":
        bucket.data["engine/index.json"] = json.dumps([{"path": path}]).encode()
    elif change == "pin":
        monkeypatch.setattr(
            retention,
            "consumer_pins",
            lambda: {"sources": {}, "pins": [{"identity": path}]},
        )
    elif change == "retry":
        bucket.fail_delete = True
        with pytest.raises(RuntimeError, match="R2 deletion failed"):
            apply(bucket, "bucket", policy, "base", report)
        report = plan(bucket, "bucket", policy)
    before = deepcopy(bucket.data)
    if change in ("object", "manifest", "index", "pin"):
        with pytest.raises(ValueError, match="changed"):
            apply(bucket, "bucket", policy, "base", report)
        assert all(bucket.data[key] == value for key, value in before.items())
        return
    apply(bucket, "bucket", policy, "base", report)
    assert not any(key.startswith(path + "/") for key in bucket.data)
    assert all(
        bucket.data[key] == value
        for key, value in before.items()
        if not key.startswith((path + "/", "retention/"))
    )
    assert github["release"] is not None and github["tag"] is not None
    assert all(paths[number] + "/engine.whl" in bucket.data for number in (0, 1))
    line = next(
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("Approved incomplete cleanup: ")
    )
    listing = json.loads(line.removeprefix("Approved incomplete cleanup: "))
    assert listing["after"] == {
        key: value
        for key, value in listing["before"].items()
        if not key.startswith(path + "/")
    }
    assert plan(bucket, "bucket", policy)["approvedIncompleteDeletions"] == []


@pytest.mark.parametrize(
    "consumer", ["Dinkster-Desktop", "dinkster-nodes", "published-pack", "native-lock"]
)
@pytest.mark.parametrize("old_naming", [False, True])
def test_old_consumer_pin_retains_native_payload_and_release_beyond_newest_ten(
    retention_store, monkeypatch, old_naming, consumer
):
    bucket, policy, paths, github = retention_store
    policy["engineMainReleases"] = 10
    releases = []
    for number in range(13):
        manifest = {
            "repository": "Kosinkadink/Dinkster",
            "version": f"1.0.0.dev{number + 1}",
            "commit": f"{number + 1:040x}",
            "tag": f"main-{number + 1:040x}",
            "workspaceWheels": ["engine.whl"],
            "artifacts": [
                {"name": name, "size": len(name.encode())}
                for name in (
                    "engine.whl",
                    "dinkster-tools-windows-x86_64.zip",
                    "dinkster-tools-linux-x86_64.zip",
                    "dinkster-tools-macos-arm64.zip",
                )
            ],
        }
        data = json.dumps(manifest).encode()
        path = "engine/" + hashlib.sha256(data).hexdigest()
        bucket.data[path + "/release-manifest.json"] = data
        bucket.data[path + "/SHA256SUMS"] = b"checksums"
        for row in manifest["artifacts"]:
            bucket.data[path + "/" + row["name"]] = row["name"].encode()
        releases.append(
            {
                "id": number + 100,
                "tag_name": manifest["tag"],
                "draft": False,
                "prerelease": True,
                "published_at": f"2026-10-{number + 1:02d}T00:00:00Z",
                "path": path,
            }
        )
    monkeypatch.setattr(
        retention,
        "github_releases",
        lambda repository: (
            releases + ([github["release"]] if github["release"] else [])
        ),
    )
    pinned = releases[0]
    consumers = {
        "sources": {"desktop": "current"},
        "pins": [
            {
                "consumer": consumer,
                "repository": "Kosinkadink/Dinkster",
                "tag": pinned["tag_name"],
            }
        ],
    }
    if consumer == "Dinkster-Desktop":
        consumers["pins"][0]["identity"] = "sha256:" + pinned["path"].split("/")[1]
    if consumer == "published-pack":
        consumers["pins"][0].pop("tag")
        consumers["pins"][0]["engine"] = ">=1.0.0.dev1,<1.0.0.dev2"
    monkeypatch.setattr(retention, "consumer_pins", lambda: consumers)
    report = plan(bucket, "bucket", policy, old_naming=old_naming)
    expected = (
        [pinned["path"], paths[0]] if consumer == "published-pack" else [pinned["path"]]
    )
    assert report["consumerProtection"] == [
        {**consumers["pins"][0], "paths": sorted(expected)}
    ]
    assert pinned["path"] in report["keep"]
    assert releases[1]["path"] in {entry["path"] for entry in report["delete"]}
    before = {
        key: data
        for key, data in bucket.data.items()
        if key.startswith(pinned["path"] + "/")
    }
    control = releases[1]
    tags = {release["tag_name"] for release in releases} | {
        github["release"]["tag_name"]
    }
    bucket.data["engine/index.json"] = json.dumps(
        [{"path": entry["path"]} for entry in report["publications"]]
    ).encode()

    def api(args, **kwargs):
        tag = args[-1].rsplit("/", 1)[-1]
        return json.dumps(
            [{"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": tag[5:]}}]
        )

    def delete(args, **kwargs):
        if "/releases/" in args[-1]:
            releases[:] = [
                r for r in releases if str(r["id"]) != args[-1].rsplit("/", 1)[-1]
            ]
            if args[-1].endswith("/7"):
                github["release"] = None
        else:
            tags.remove(args[-1].rsplit("/", 1)[-1])

    monkeypatch.setattr(retention.subprocess, "check_output", api)
    monkeypatch.setattr(retention.subprocess, "run", delete)
    apply(bucket, "bucket", policy, "engine", report)
    assert all(bucket.data[key] == data for key, data in before.items())
    assert len(before) == 6
    assert pinned in releases and pinned["tag_name"] in tags
    assert not any(key.startswith(control["path"] + "/") for key in bucket.data)
    assert control["tag_name"] not in tags
    assert control not in releases
    assert pinned["path"] in {
        row["path"] for row in json.loads(bucket.data["engine/index.json"])
    }
    assert paths[1] in report["keep"]


@pytest.mark.parametrize("when", ["plan", "apply", "changed"])
def test_consumer_read_failure_or_change_prevents_deletion(
    retention_store, monkeypatch, when
):
    bucket, policy, _, github = retention_store
    report = plan(bucket, "bucket", policy)
    before = deepcopy(bucket.data)

    def pins():
        if when == "changed":
            return {"sources": {"desktop": "changed"}, "pins": []}
        raise RuntimeError("Consumer source unreadable")

    monkeypatch.setattr(retention, "consumer_pins", pins)
    with pytest.raises((RuntimeError, ValueError), match="[Cc]onsumer"):
        if when == "plan":
            plan(bucket, "bucket", policy)
        else:
            apply(bucket, "bucket", policy, "engine", report)
    assert bucket.data == before
    assert github["release"] is not None and github["tag"] is not None


@pytest.fixture
def published_consumers(monkeypatch):
    project = "[tool.uv.sources]\n" + "\n".join(
        f'{name} = {{url = "https://github.com/Kosinkadink/Dinkster/releases/download/main-live/{name}.whl"}}'
        for name in (
            "dinkster",
            "dinkster-api",
            "dinkster-engine",
            "dinkster-supervisor",
        )
    )
    registry = {
        "packs/index.json": {
            "items": [
                {
                    "name": "dinkster-image",
                    "publisher": "dinkster",
                    "url": "packs/dinkster-image/index.json",
                },
                {"name": "third-party", "publisher": "someone-else", "url": "ignored"},
            ]
        },
        "packs/dinkster-image/index.json": {"items": []},
    }
    locks = {}
    for version, tag, requirement in (
        ("0.1", "main-old", "==1.0.0.dev1"),
        ("0.2", "main-new", ">=1.0.0.dev2,<2"),
    ):
        data = json.dumps(
            {
                "packages": [
                    {
                        "wheels": [
                            {
                                "url": f"https://github.com/Kosinkadink/Dinkster/releases/download/{tag}/engine.whl"
                            }
                        ]
                    }
                ]
            }
        ).encode()
        digest = blake3.blake3(data).hexdigest()
        path = f"locks/blake3/{digest}.json"
        locks[path] = data
        registry["packs/dinkster-image/index.json"]["items"].append(
            {
                "name": "dinkster-image",
                "version": version,
                "engine": requirement,
                "installLocks": {
                    "linux-cpu": {
                        "url": path,
                        "digest": "blake3:" + digest,
                        "size": len(data),
                    }
                },
            }
        )

    def read(url, **kwargs):
        path = url.removeprefix("https://registry.dinkster.org/static/")
        return io.BytesIO(
            locks[path] if path in locks else json.dumps(registry[path]).encode()
        )

    monkeypatch.setattr(retention.urllib.request, "urlopen", read)
    retention.published_lock.cache_clear()
    yield project.encode(), registry, locks
    retention.published_lock.cache_clear()


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "format",
        "tag",
        "digest",
        "bases",
        "missing",
        "fixture-commit",
        "fixture-digest",
        "fixture-source",
        "fixture-engine",
        "fixture-base",
        "lock-digest",
        "lock-url",
        "lock-missing",
        "registry-empty",
        "live-pin",
    ],
)
def test_public_pin_sources_are_required_and_validated(
    monkeypatch, invalid, published_consumers
):
    documents = {
        "Dinkster-Desktop": {
            "repository": "Kosinkadink/Dinkster",
            "releaseTag": "main-tools",
            "manifest": {"sha256": "a" * 64},
        },
        "Dinkster-Environments": {
            "format": "dinkster.consumer-pins/1",
            "consumers": {
                "dinkster-registry": {
                    "repository": "Kosinkadink/Dinkster",
                    "releaseTag": "main-packs",
                }
            },
            "nonReleaseConsumers": {
                "registry-fixtures": {
                    "repository": "Kosinkadink/dinkster-registry-service",
                    "commit": "c" * 40,
                    "path": "scripts/release-packs.lock",
                    "sha256": "d" * 64,
                    "source": "registry:https://registry.dinkster.org",
                    "engineReleaseDependency": False,
                    "baseReleaseDependency": False,
                }
            },
        },
        "Dinkster": {"linux-cpu": "b" * 64},
    }
    if invalid == "format":
        documents["Dinkster-Environments"]["format"] = "unknown"
    elif invalid == "tag":
        documents["Dinkster-Desktop"]["releaseTag"] = "../wrong"
    elif invalid == "digest":
        documents["Dinkster-Desktop"]["manifest"]["sha256"] = "short"
    elif invalid == "bases":
        documents["Dinkster"] = {}
    elif invalid == "missing":
        del documents["Dinkster-Desktop"]["releaseTag"]
    elif invalid and invalid.startswith("fixture-"):
        field, value = {
            "fixture-commit": ("commit", "short"),
            "fixture-digest": ("sha256", "invalid"),
            "fixture-source": ("source", "https://example.com/engine.zip"),
            "fixture-engine": ("engineReleaseDependency", True),
            "fixture-base": ("baseReleaseDependency", "false"),
        }[invalid]
        documents["Dinkster-Environments"]["nonReleaseConsumers"]["registry-fixtures"][
            field
        ] = value

    project, registry, locks = published_consumers
    binding = registry["packs/dinkster-image/index.json"]["items"][0]["installLocks"][
        "linux-cpu"
    ]
    if invalid == "lock-digest":
        locks[binding["url"]] = b"broken"
    elif invalid == "lock-url":
        binding["url"] = "https://attacker.invalid/lock.json"
    elif invalid == "lock-missing":
        registry["packs/dinkster-image/index.json"]["items"][0]["installLocks"] = {}
    elif invalid == "registry-empty":
        registry["packs/index.json"]["items"] = []
    elif invalid == "live-pin":
        project = project.replace(
            b"https://github.com/Kosinkadink/Dinkster/", b"https://attacker.invalid/"
        )

    projects = {
        "main": project,
        "feature/node-declaration": project
        + b"\n"
        + project.replace(b"tool.uv.sources", b"tool.dinkster.published").replace(
            b"main-live", b"v1.0.0"
        ),
    }

    def read(args, **kwargs):
        repository = args[-1].split("/")[2]
        if repository == "dinkster-nodes":
            return projects[args[-1].split("?ref=")[1]]
        return json.dumps(documents[repository]).encode()

    monkeypatch.setattr(retention.subprocess, "check_output", read)
    if invalid:
        with pytest.raises((ValueError, KeyError)):
            retention.consumer_pins()
    else:
        result = retention.consumer_pins()
        documents["Dinkster-Environments"]["inFlightMirrors"] = {
            "next": {"scope": "tools", "identity": "sha256:" + "e" * 64}
        }
        mirrors = retention.consumer_pins(mirror_only=True)
        assert [p for p in mirrors["pins"] if "wheel" not in p] == result["pins"][
            :3
        ] + [
            {
                "consumer": "next",
                "repository": "Kosinkadink/Dinkster",
                "scope": "tools",
                "identity": "sha256:" + "e" * 64,
            }
        ]
        assert {(p["consumer"], p["tag"]) for p in mirrors["pins"] if "wheel" in p} == {
            (f"dinkster-nodes/{branch}:{package}", tag)
            for branch, tag in (
                ("main", "main-live"),
                ("feature/node-declaration", "v1.0.0"),
            )
            for package in ("dinkster", "dinkster-api")
        }
        projects["main"] = projects["feature/node-declaration"]
        integrated = retention.consumer_pins(mirror_only=True)
        assert {
            p["wheel"]: p["tag"]
            for p in integrated["pins"]
            if p["consumer"].startswith("dinkster-nodes/main:")
        } == {"dinkster.whl": "v1.0.0", "dinkster-api.whl": "v1.0.0"}
        assert (
            "repos/Kosinkadink/Dinkster/contents/scripts/base_bundles.json"
            "?ref=feature/node-declaration" in mirrors["sources"]
        )
        assert {
            pin["tag"]
            for pin in result["pins"]
            if pin["consumer"].startswith("dinkster-nodes/main:")
        } == {"main-live"}
        assert {
            pin.get("tag")
            for pin in result["pins"]
            if pin["consumer"].startswith("dinkster-image@")
        } == {None, "main-old", "main-new"}
        assert result["nonReleaseConsumers"] == {
            "registry-fixtures": {
                "repository": "Kosinkadink/dinkster-registry-service",
                "commit": "c" * 40,
                "path": "scripts/release-packs.lock",
                "sha256": "d" * 64,
                "source": "registry:https://registry.dinkster.org",
                "engineReleaseDependency": False,
                "baseReleaseDependency": False,
            }
        }
        assert result["pins"][:3] == [
            {
                "consumer": "Dinkster-Desktop",
                "repository": "Kosinkadink/Dinkster",
                "tag": "main-tools",
                "identity": "sha256:" + "a" * 64,
                "status": "active",
            },
            {
                "consumer": "dinkster-registry",
                "repository": "Kosinkadink/Dinkster",
                "tag": "main-packs",
                "status": "active",
            },
            {
                "consumer": "Dinkster",
                "repository": "Kosinkadink/Dinkster-Environments",
                "variant": "linux-cpu",
                "identity": "sha256:" + "b" * 64,
            },
        ]


@pytest.mark.parametrize("old_naming", [False, True])
def test_new_consumer_pin_blocks_a_preexisting_deletion_journal(
    retention_store, monkeypatch, old_naming
):
    bucket, policy, paths, github = retention_store
    report = plan(bucket, "bucket", policy)
    pending = report["delete"][0]
    bucket.data["retention/engine-pending.json"] = json.dumps(
        {
            "delete": [
                {
                    **pending,
                    "objects": [
                        {
                            "Key": key,
                            "Size": len(data),
                            "ETag": hashlib.sha256(data).hexdigest(),
                        }
                        for key, data in bucket.data.items()
                        if key.startswith(paths[0] + "/")
                    ],
                }
            ]
        }
    ).encode()
    consumers = {
        "sources": {"desktop": "new"},
        "pins": [
            {
                "consumer": "Desktop",
                "repository": "Kosinkadink/Dinkster",
                "tag": pending["tag"],
            }
        ],
    }
    monkeypatch.setattr(retention, "consumer_pins", lambda: consumers)
    report = plan(bucket, "bucket", policy, old_naming=old_naming)
    assert paths[0] in report["keep"] and report["delete"] == []
    before = {
        key: data for key, data in bucket.data.items() if key.startswith(paths[0] + "/")
    }
    with pytest.raises(ValueError, match="no longer safe"):
        apply(bucket, "bucket", policy, "engine", report)
    assert all(bucket.data[key] == data for key, data in before.items())
    assert github["release"] is not None and github["tag"] is not None


@pytest.mark.parametrize("missing", ["deletionApproval", "dryRunListing"])
def test_apply_needs_both_recorded_gates(retention_store, missing):
    bucket, policy, _, github = retention_store
    report = plan(bucket, "bucket", policy)
    before = deepcopy(bucket.data)
    policy[missing] = None
    with pytest.raises(ValueError, match=missing):
        apply(bucket, "bucket", policy, "engine", report)
    assert bucket.data == before
    assert bucket.writes == 0
    assert github["release"] is not None


@pytest.mark.parametrize("gate", ["deletionApproval", "dryRunListing", "--dry-run"])
@pytest.mark.parametrize("old_naming", [False, True])
def test_cli_emits_dry_run_without_deleting_before_all_gates(
    retention_store, gate, monkeypatch, tmp_path, old_naming
):
    bucket, policy, paths, github = retention_store
    if gate != "--dry-run":
        policy[gate] = None
    config = tmp_path / "retention.json"
    config.write_text(json.dumps(policy))
    output = tmp_path / "report.json"
    args = ["signed_retention.py", "--config", str(config), "--output", str(output)]
    if gate == "--dry-run":
        args.append(gate)
    if old_naming:
        args.append("--old-naming")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr("publication.object_store", lambda: bucket)
    monkeypatch.setenv("R2_BUCKET", "bucket")
    before = deepcopy(bucket.data)
    signed_retention.main()
    report = json.loads(output.read_bytes())
    assert report["mode"] == "dry-run"
    assert report["oldNaming"] is old_naming
    assert [row["path"] for row in report["delete"]] == [paths[0]]
    assert all(bucket.data[key] == value for key, value in before.items())
    assert github["release"] is not None
    assert github["tag"] is not None
    assert "retention/base-pending.json" not in bucket.data
    assert json.loads(bucket.data["retention/publication-lock.json"])["owner"] is None


def test_cli_lock_wrapper_does_not_run_a_second_retention_step(
    retention_store, monkeypatch, tmp_path
):
    bucket, policy, _, github = retention_store
    config = tmp_path / "retention.json"
    config.write_text(json.dumps(policy))
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "signed_retention.py",
            "--config",
            str(config),
            "--output",
            str(output),
            "--scope",
            "engine",
            "--command",
            "publisher",
        ],
    )
    monkeypatch.setattr("publication.object_store", lambda: bucket)
    monkeypatch.setenv("R2_BUCKET", "bucket")

    def publisher(args, **kwargs):
        assert json.loads(bucket.data["retention/publication-lock.json"])["owner"]
        bucket.data["published"] = b"new publication"

    monkeypatch.setattr(retention.subprocess, "run", publisher)
    before = deepcopy(bucket.data)
    signed_retention.main()
    assert bucket.data["published"] == b"new publication"
    assert all(bucket.data[key] == value for key, value in before.items())
    assert not output.exists()
    assert github["release"] is not None
    assert github["tag"] is not None


def test_cli_application_reports_final_inventory_and_preserved_channel(
    retention_store, monkeypatch, tmp_path, capsys
):
    bucket, policy, paths, github = retention_store
    config = tmp_path / "retention.json"
    config.write_text(json.dumps(policy))
    monkeypatch.setattr(
        sys,
        "argv",
        ["signed_retention.py", "--config", str(config), "--scope", "engine"],
    )
    monkeypatch.setattr("publication.object_store", lambda: bucket)
    monkeypatch.setenv("R2_BUCKET", "bucket")
    channel = bucket.data["channels/nightly.json"]
    signed_retention.main()
    summary = json.loads(
        capsys.readouterr().out.split("Retention after application: ")[1]
    )
    assert summary["bucketBytes"] == bucket.listed_bytes
    assert summary["channels"] == {"channels/nightly.json": read_channel(channel)}
    assert bucket.data["channels/nightly.json"] == channel
    assert paths[1] + "/engine.whl" in bucket.data
    assert not any(key.startswith(paths[0] + "/") for key in bucket.data)
    assert github["release"] is None
    assert github["tag"] is None


@pytest.mark.parametrize(
    "tag_kind", ["lightweight", "annotated", "unmatched", "absent", "unknown-manifest"]
)
def test_partial_deletion_retains_manifestless_remainder_and_journal(
    retention_store, tag_kind
):
    bucket, policy, paths, github = retention_store
    if tag_kind == "annotated":
        github["tag"] = {"type": "tag", "sha": "c" * 40}
    elif tag_kind == "unmatched":
        github["tag"] = {"type": "commit", "sha": "d" * 40}
    elif tag_kind == "absent":
        github["release"] = None
        github["tag"] = None
    if tag_kind == "unknown-manifest":
        bucket.data[paths[0] + "/pending-manifest.json"] = b"{}"
    retained = {
        key: data
        for key, data in bucket.data.items()
        if key.startswith(paths[1] + "/") or key.startswith("channels/")
    }
    report = plan(bucket, "bucket", policy)
    bucket.fail_delete = True
    with pytest.raises(RuntimeError, match="R2 deletion failed"):
        apply(bucket, "bucket", policy, "engine", report)
    assert "retention/engine-pending.json" in bucket.data
    assert github["release"] is None
    # The first deletion removed the old manifest, not all its payloads.
    assert paths[0] + "/release-manifest.json" not in bucket.data
    assert paths[0] + "/engine.whl" in bucket.data
    before = deepcopy(bucket.data)
    github_before = deepcopy(github)
    report = plan(bucket, "bucket", policy)
    if tag_kind == "unknown-manifest":
        assert paths[0] in report["unclassifiedDirectories"]
        assert paths[0] not in report["keep"]
        assert paths[0] not in {
            entry["path"] for entry in report["retainedIncompletePublications"]
        }
    else:
        assert paths[0] in report["keep"]
        assert paths[0] in {
            entry["path"] for entry in report["retainedIncompletePublications"]
        }
    assert report["delete"] == []
    with pytest.raises(ValueError, match="no longer safe"):
        apply(bucket, "bucket", policy, "engine", report)
    assert bucket.data == before
    assert github == github_before
    assert all(bucket.data[key] == data for key, data in retained.items())


def test_resume_refuses_changed_payload(retention_store):
    bucket, policy, paths, _ = retention_store
    bucket.fail_delete = True
    with pytest.raises(RuntimeError, match="R2 deletion failed"):
        apply(bucket, "bucket", policy, "engine", plan(bucket, "bucket", policy))
    bucket.data[paths[0] + "/engine.whl"] = b"changed"
    before = deepcopy(bucket.data)
    with pytest.raises(ValueError, match="changed since planning"):
        plan(bucket, "bucket", policy)
    assert bucket.data == before


def test_multiple_directories_resume_after_payload_delete_and_index_failure(
    retention_store,
):
    bucket, policy, paths, _ = retention_store
    manifest = json.loads(bucket.data[paths[0] + "/release-manifest.json"])
    manifest.update(commit="e" * 40, tag="main-" + "e" * 40)
    data = json.dumps(manifest).encode()
    extra = "engine/" + hashlib.sha256(data).hexdigest()
    bucket.data[extra + "/release-manifest.json"] = data
    bucket.data[extra + "/engine.whl"] = b"payload"
    bucket.data[extra + "/SHA256SUMS"] = b"checksums"
    bucket.data["engine/index.json"] = json.dumps(
        [{"path": path} for path in [paths[1], extra, paths[0]]]
    ).encode()
    report = plan(bucket, "bucket", policy)
    assert {row["path"] for row in report["delete"]} == {paths[0], extra}
    bucket.fail_put = "engine/index.json"
    with pytest.raises(RuntimeError, match="Index write failed"):
        apply(bucket, "bucket", policy, "engine", report)
    assert not any(key.startswith(paths[0] + "/") for key in bucket.data)
    assert extra + "/engine.whl" in bucket.data
    assert "retention/engine-pending.json" in bucket.data
    apply(bucket, "bucket", policy, "engine", plan(bucket, "bucket", policy))
    assert not any(key.startswith(extra + "/") for key in bucket.data)
    assert json.loads(bucket.data["engine/index.json"]) == [{"path": paths[1]}]
    assert "retention/engine-pending.json" not in bucket.data


def test_resume_stops_if_channel_moves_to_a_pending_directory(retention_store):
    bucket, policy, paths, _ = retention_store
    bucket.fail_put = "engine/index.json"
    with pytest.raises(RuntimeError, match="Index write failed"):
        apply(bucket, "bucket", policy, "engine", plan(bucket, "bucket", policy))
    channel = read_channel(bucket.data["channels/nightly.json"])
    channel["engine"]["release"] = "sha256:" + paths[0].split("/")[1]
    channel["engine"]["locations"][0]["path"] = paths[0] + "/release-manifest.json"
    bucket.data["channels/nightly.json"] = channel_json(channel)
    before = deepcopy(bucket.data)
    with pytest.raises(ValueError, match="Channel target is missing or incomplete"):
        plan(bucket, "bucket", policy)
    assert bucket.data == before


def test_completed_directory_retry_cannot_remove_a_newly_retained_shared_tag(
    retention_store,
):
    bucket, policy, paths, github = retention_store
    manifest = json.loads(bucket.data[paths[0] + "/release-manifest.json"])
    bucket.fail_put = "engine/index.json"
    with pytest.raises(RuntimeError, match="Index write failed"):
        apply(bucket, "bucket", policy, "engine", plan(bucket, "bucket", policy))
    manifest["builtAt"] = "2026-11-04T00:00:00Z"
    data = json.dumps(manifest).encode()
    path = "engine/" + hashlib.sha256(data).hexdigest()
    bucket.data[path + "/release-manifest.json"] = data
    bucket.data[path + "/engine.whl"] = b"payload"
    bucket.data[path + "/SHA256SUMS"] = b"checksums"
    channel = read_channel(bucket.data["channels/nightly.json"])
    channel["engine"]["release"] = "sha256:" + path.split("/")[1]
    channel["engine"]["locations"][0]["path"] = path + "/release-manifest.json"
    bucket.data["channels/nightly.json"] = channel_json(channel)
    github["release"] = {
        "id": 7,
        "tag_name": manifest["tag"],
        "draft": False,
        "prerelease": True,
    }
    github["tag"] = {"type": "commit", "sha": manifest["commit"]}
    with pytest.raises(ValueError, match="Pending deletion is no longer safe"):
        apply(bucket, "bucket", policy, "engine", plan(bucket, "bucket", policy))
    assert github["release"] is not None
    assert github["tag"] is not None
    assert bucket.data[path + "/engine.whl"] == b"payload"


@pytest.mark.parametrize("damage", [None, "alias-parts", "missing-index"])
def test_base_inventory_orders_aliases_by_index_not_republication_date(
    retention_store, damage
):
    bucket, policy, _, _ = retention_store
    manifest = json.loads(
        (Path(__file__).parent / "fixtures/base/linux-cpu.json").read_bytes()
    )
    manifest["archive"]["parts"] = [
        {"filename": "base.tar.zst.001", "size": 3, "sha256": "a" * 64}
    ]
    identity = manifest["id"]
    original = "base/linux-cpu/" + identity[7:]
    label = "2026-11-03-py3.14.10-torch2.14.1-" + identity[7:15]
    alias = "base/linux-cpu/" + label
    extras = {"format": "dinkster.extras/1", "base": identity, "variant": "linux-cpu"}
    for path in (original, alias):
        document = deepcopy(manifest)
        if path == alias:
            document.update(label=label, builtAt="2026-11-03T00:00:00Z")
            if damage == "alias-parts":
                document["archive"]["parts"][0]["sha256"] = "b" * 64
        bucket.data[path + "/manifest.json"] = json.dumps(document).encode()
        bucket.data[path + "/extras.json"] = json.dumps(extras).encode()
        bucket.data[path + "/base.tar.zst.001"] = b"abc"
    if damage != "missing-index":
        bucket.data["base/linux-cpu/index.json"] = json.dumps(
            [{"path": alias}, {"path": original}]
        ).encode()
    channel = read_channel(bucket.data["channels/nightly.json"])
    channel["base"]["linux-cpu"] = {
        "id": identity,
        "locations": [{"type": "mirror", "path": alias + "/manifest.json"}],
    }
    bucket.data["channels/nightly.json"] = channel_json(channel)
    policy["verifiedAliasPaths"] = [alias]
    before = deepcopy(bucket.data)
    if damage:
        with pytest.raises(
            ValueError, match="different payloads|Missing publication order"
        ):
            plan(bucket, "bucket", policy)
    else:
        report = plan(bucket, "bucket", policy)
        details = report["baseVariants"]["linux-cpu"]
        assert details["targets"] == [alias]
        assert details["pending"] == []
        assert details["previous"] == []
        assert details["aliases"][0]["publicationOrder"] == 1
        assert details["aliases"][0]["deletablePaths"] == [original]
    assert bucket.data == before
    assert bucket.writes == 0


@pytest.fixture
def base_retention_store(retention_store, monkeypatch):
    from bundles import manifest_id

    bucket, policy, _, _ = retention_store
    template = json.loads(
        (Path(__file__).parent / "fixtures/base/linux-cpu.json").read_bytes()
    )
    paths = []
    manifests = []
    for protocol in (11, 12, 13):
        manifest = deepcopy(template)
        manifest["builtAt"] = datetime.now(UTC).isoformat()
        manifest["workerProtocol"] = protocol
        manifest["id"] = manifest_id(manifest)
        manifest["archive"]["parts"] = [
            {"filename": "base.tar.zst.001", "size": 3, "sha256": "a" * 64}
        ]
        paths.append("base/linux-cpu/" + manifest["id"][7:])
        manifests.append(manifest)
    label = "2026-11-04-py3.14.10-torch2.14.1-" + manifests[1]["id"][7:15]
    alias = "base/linux-cpu/" + label
    manifests.append({**deepcopy(manifests[1]), "label": label})
    for path, manifest in zip([*paths, alias], manifests, strict=True):
        bucket.data[path + "/manifest.json"] = json.dumps(manifest).encode()
        bucket.data[path + "/extras.json"] = json.dumps(
            {
                "format": "dinkster.extras/1",
                "base": manifest["id"],
                "variant": "linux-cpu",
            }
        ).encode()
        bucket.data[path + "/base.tar.zst.001"] = b"abc"
    bucket.data["base/linux-cpu/index.json"] = json.dumps(
        [{"path": path} for path in [alias, *reversed(paths)]]
    ).encode()
    channel = read_channel(bucket.data["channels/nightly.json"])
    channel["base"]["linux-cpu"] = {
        "id": manifests[1]["id"],
        "locations": [{"type": "mirror", "path": alias + "/manifest.json"}],
    }
    bucket.data["channels/nightly.json"] = channel_json(channel)
    policy["verifiedAliasPaths"] = [alias]
    releases = {
        "base-linux-cpu-" + path.rsplit("/", 1)[1]: {
            "id": number,
            "tag_name": "base-linux-cpu-" + path.rsplit("/", 1)[1],
            "draft": False,
            "prerelease": False,
        }
        for number, path in enumerate([*paths, alias], 101)
    }
    tags = {tag: {"type": "commit", "sha": "f" * 40} for tag in releases}

    def delete_api(args, **kwargs):
        if "/releases/" in args[-1]:
            identifier = int(args[-1].rsplit("/", 1)[1])
            for tag, release in list(releases.items()):
                if release["id"] == identifier:
                    del releases[tag]
        else:
            tags.pop(args[-1].rsplit("/", 1)[1], None)

    def read_api(args, **kwargs):
        tag = args[-1].rsplit("/", 1)[1]
        return json.dumps(
            [{"ref": "refs/tags/" + tag, "object": tags[tag]}] if tag in tags else []
        )

    monkeypatch.setattr(
        retention, "github_releases", lambda repo: list(releases.values())
    )
    monkeypatch.setattr(retention.subprocess, "check_output", read_api)
    monkeypatch.setattr(retention.subprocess, "run", delete_api)
    monkeypatch.setenv("GITHUB_REPOSITORY", "Kosinkadink/Dinkster-Environments")
    return bucket, policy, paths, alias, releases, tags


def test_republishing_after_hash_alias_deletion_does_not_restart_grace(
    base_retention_store, monkeypatch
):
    bucket, policy, paths, alias, releases, tags = base_retention_store
    old_time = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    for path in (paths[1], alias):
        manifest = json.loads(bucket.data[path + "/manifest.json"])
        manifest["builtAt"] = old_time
        bucket.data[path + "/manifest.json"] = json.dumps(manifest).encode()
    identity = json.loads(bucket.data[paths[0] + "/manifest.json"])["id"]
    consumers = {
        "sources": {},
        "pins": [
            {
                "repository": "Kosinkadink/Dinkster-Environments",
                "variant": "linux-cpu",
                "identity": identity,
            }
        ],
    }
    monkeypatch.setattr(retention, "consumer_pins", lambda: consumers)
    report = plan(bucket, "bucket", policy)
    assert paths[0] in report["keep"]
    apply(bucket, "bucket", policy, "base", report)
    assert not any(key.startswith(paths[1] + "/") for key in bucket.data)
    manifest = json.loads(bucket.data[alias + "/manifest.json"])
    manifest["builtAt"] = datetime.now(UTC).isoformat()
    bucket.data[alias + "/manifest.json"] = json.dumps(manifest).encode()
    consumers["pins"] = []
    report = plan(bucket, "bucket", policy)
    assert paths[0] not in report["keep"]
    assert paths[0] in {row["path"] for row in report["delete"]}
    assert alias in report["keep"] and paths[2] in report["keep"]


@pytest.mark.parametrize("failure", [None, "partial-delete", "index-write"])
def test_alias_removal_keeps_generation_order_after_index_rebuild(
    base_retention_store, failure
):
    bucket, policy, paths, alias, releases, tags = base_retention_store
    report = plan(bucket, "bucket", policy)
    details = report["baseVariants"]["linux-cpu"]
    assert details["previous"] == [paths[0]]
    assert details["pending"] == [paths[2]]
    assert [row["path"] for row in report["delete"] if row["variant"]] == [paths[1]]
    if failure:
        bucket.fail_delete = failure == "partial-delete"
        bucket.fail_put = (
            "base/linux-cpu/index.json" if failure == "index-write" else None
        )
        with pytest.raises(RuntimeError, match="R2 deletion failed|Index write failed"):
            apply(bucket, "bucket", policy, "base", report)
        report = plan(bucket, "bucket", policy)
    if failure == "partial-delete":
        before = deepcopy(bucket.data)
        assert paths[1] in report["keep"]
        assert paths[1] in {
            entry["path"] for entry in report["retainedIncompletePublications"]
        }
        with pytest.raises(ValueError, match="no longer safe"):
            apply(bucket, "bucket", policy, "base", report)
        assert all(bucket.data[key] == value for key, value in before.items())
    else:
        apply(bucket, "bucket", policy, "base", report)
        assert not any(key.startswith(paths[1] + "/") for key in bucket.data)
    assert "base-linux-cpu-" + paths[1].rsplit("/", 1)[1] not in releases
    assert "base-linux-cpu-" + paths[1].rsplit("/", 1)[1] not in tags
    assert "base-linux-cpu-" + alias.rsplit("/", 1)[1] in releases
    assert "base-linux-cpu-" + alias.rsplit("/", 1)[1] in tags
    # The publisher rebuilds its index from the remaining manifests. The alias
    # has fresh descriptive metadata, but is not the newest content generation.
    bucket.data["base/linux-cpu/index.json"] = json.dumps(
        [{"path": path} for path in [alias, paths[2], paths[0]]]
    ).encode()
    report = plan(bucket, "bucket", policy)
    assert report["baseVariants"]["linux-cpu"]["previous"] == [paths[0]]
    assert report["baseVariants"]["linux-cpu"]["pending"] == [paths[2]]
    assert not any(row["variant"] for row in report["delete"])
    channel = read_channel(bucket.data["channels/nightly.json"])
    manifest = json.loads(bucket.data[paths[2] + "/manifest.json"])
    channel["base"]["linux-cpu"]["id"] = manifest["id"]
    channel["base"]["linux-cpu"]["locations"][0]["path"] = paths[2] + "/manifest.json"
    bucket.data["channels/nightly.json"] = channel_json(channel)
    report = plan(bucket, "bucket", policy)
    assert report["baseVariants"]["linux-cpu"]["previous"] == [alias]
    assert report["baseVariants"]["linux-cpu"]["pending"] == []
    assert [row["path"] for row in report["delete"] if row["variant"]] == [paths[0]]


@pytest.mark.parametrize("old_naming", [False, True])
def test_base_content_pin_retains_old_payload_without_changing_alias_cleanup(
    base_retention_store, monkeypatch, old_naming
):
    bucket, policy, paths, alias, releases, tags = base_retention_store
    policy["basePredecessors"] = 0
    identity = json.loads(bucket.data[paths[0] + "/manifest.json"])["id"]
    alias_identity = json.loads(bucket.data[alias + "/manifest.json"])["id"]
    consumers = {
        "sources": {"bases": "current"},
        "pins": [
            {
                "consumer": "Dinkster",
                "repository": "Kosinkadink/Dinkster-Environments",
                "variant": "linux-cpu",
                "identity": value,
            }
            for value in (identity, alias_identity)
        ],
    }
    monkeypatch.setattr(retention, "consumer_pins", lambda: consumers)
    report = plan(bucket, "bucket", policy, old_naming=old_naming)
    assert paths[0] in report["keep"]
    assert alias in report["keep"] and paths[1] not in report["keep"]
    before = {
        key: value
        for key, value in bucket.data.items()
        if key.startswith(paths[0] + "/")
    }
    apply(bucket, "bucket", policy, "base", report)
    assert all(bucket.data[key] == value for key, value in before.items())
    tag = "base-linux-cpu-" + paths[0].rsplit("/", 1)[1]
    assert tag in releases and tag in tags
    assert not any(key.startswith(paths[1] + "/") for key in bucket.data)


@pytest.mark.parametrize("old_naming", [False, True])
def test_unresolved_consumer_pin_reports_its_identity_and_refuses_all_deletion(
    retention_store, monkeypatch, tmp_path, old_naming
):
    bucket, policy, _, github = retention_store
    monkeypatch.setattr(
        retention,
        "consumer_pins",
        lambda: {
            "sources": {},
            "pins": [
                {
                    "consumer": "Desktop",
                    "repository": "Kosinkadink/Dinkster",
                    "tag": "main-missing",
                    "status": "unresolved-deleted",
                }
            ],
        },
    )
    before = deepcopy(bucket.data)
    report = plan(bucket, "bucket", policy, old_naming=old_naming)
    assert report["unresolvedConsumerPins"] == [
        {
            "consumer": "Desktop",
            "repository": "Kosinkadink/Dinkster",
            "tag": "main-missing",
            "status": "unresolved-deleted",
        }
    ]
    assert report["delete"] == [] and report["reclaimedBytes"] == 0
    with pytest.raises(ValueError, match="Unresolved consumer pins"):
        apply(bucket, "bucket", policy, "engine", report)
    assert bucket.data == before
    assert github["release"] is not None and github["tag"] is not None
    config = tmp_path / "retention.json"
    config.write_text(json.dumps(policy))
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["signed_retention.py", "--config", str(config), "--output", str(output)],
    )
    monkeypatch.setattr("publication.object_store", lambda: bucket)
    monkeypatch.setenv("R2_BUCKET", "bucket")
    signed_retention.main()
    assert (
        json.loads(output.read_bytes())["unresolvedConsumerPins"]
        == report["unresolvedConsumerPins"]
    )
    assert all(bucket.data[key] == value for key, value in before.items())
    assert github["release"] is not None and github["tag"] is not None


def test_old_naming_overrides_windows_but_not_channels_stable_pins_or_incomplete(
    publications, channel
):
    for number in (2, 3, 5):
        publications[number]["path"] = "engine/" + f"{number:064x}"
        publications[number]["tag"] = "main-" + f"{number:040x}"
    publications[3]["complete"] = False
    publications[4]["thirdPartyWheels"] = False
    publications[4]["path"] = (
        "engine/2026-11-03-0.0.3.dev1793707626+g" + "a" * 40 + "-12345678"
    )
    publications[4]["tag"] = "main-" + publications[4]["path"].split("/")[1]
    selection = select_publications(
        publications,
        [channel],
        engine_count=10,
        predecessors=1,
        now=datetime(2026, 10, 4, tzinfo=UTC),
        pinned_paths=frozenset({publications[2]["path"]}),
        old_naming=True,
    )
    assert set(selection["keep"]) == {
        "engine/build-0",
        "engine/build-1",
        publications[2]["path"],
        publications[3]["path"],
        *(
            f"base/{variant}/{number:064x}"
            for variant in ("linux-cpu", "win-cpu")
            for number in (2, 3)
        ),
    }


@pytest.mark.parametrize(
    "failure", [None, "identity", "unclassified", "incomplete", "appeared", "retry"]
)
@pytest.mark.parametrize("archive", [False, True])
def test_old_base_release_without_bucket_directory_uses_guarded_retention(
    base_retention_store, monkeypatch, failure, archive
):
    from bundles import IDENTITY_FIELDS, canonical

    bucket, policy, paths, alias, releases, tags = base_retention_store
    path = paths[0]
    manifest = json.loads(bucket.data[path + "/manifest.json"])
    for key in list(bucket.data):
        if key.startswith(path + "/"):
            del bucket.data[key]
    index_key = "base/linux-cpu/index.json"
    index = json.loads(bucket.data[index_key])
    bucket.data[index_key] = json.dumps(
        [row for row in index if row["path"] != path]
    ).encode()
    tag = "base-linux-cpu-" + path.rsplit("/", 1)[1]
    if not archive:
        manifest["parts"] = manifest.pop("archive")["parts"]
        digest = hashlib.sha256(
            canonical({field: manifest[field] for field in IDENTITY_FIELDS})
        ).hexdigest()
        manifest["id"] = "sha256:" + digest
        path = "base/linux-cpu/" + digest
        new_tag = "base-linux-cpu-" + digest
        releases[new_tag] = {**releases.pop(tag), "tag_name": new_tag}
        tags[new_tag] = tags.pop(tag)
        tag = new_tag
        paths[0] = path
    releases[tag]["assets"] = [{"name": "manifest.json", "id": 44}]
    read_api = retention.subprocess.check_output

    def read(args, **kwargs):
        if "/releases/assets/" in args[-1]:
            return json.dumps(manifest).encode()
        return read_api(args, **kwargs)

    monkeypatch.setattr(retention.subprocess, "check_output", read)
    if failure == "identity":
        manifest["workerProtocol"] += 1
    if failure == "unclassified":
        bucket.data[path + "/unexpected-manifest.json"] = b"{}"
    if failure == "incomplete":
        bucket.data[path + "/unexpected.bin"] = b"unknown"
        report = plan(bucket, "bucket", policy, old_naming=True)
        assert path in report["keep"]
        assert path not in {entry["path"] for entry in report["delete"]}
        assert path in {
            entry["path"] for entry in report["retainedIncompletePublications"]
        }
        assert tag in releases and tag in tags
        return
    if failure in ("identity", "unclassified"):
        before = deepcopy(bucket.data)
        with pytest.raises(ValueError, match="identity mismatch|Unclassified"):
            plan(bucket, "bucket", policy, old_naming=True)
        assert bucket.data == before and tag in releases and tag in tags
        return
    report = plan(bucket, "bucket", policy, old_naming=True)
    selected = [row for row in report["delete"] if row["variant"] == "linux-cpu"]
    assert {row["path"] for row in selected} == set(paths)
    orphan = next(row for row in selected if row["path"] == path)
    assert orphan["releaseOnly"] is True and orphan["size"] == 0
    assert alias in report["keep"]
    if failure == "appeared":
        bucket.data[path + "/unexpected.bin"] = b"new"
        with pytest.raises(ValueError, match="no longer empty"):
            apply(bucket, "bucket", policy, "base", report)
        assert tag in releases and tag in tags
        return
    if failure == "retry":
        bucket.fail_put = index_key
        with pytest.raises(RuntimeError, match="Index write failed"):
            apply(bucket, "bucket", policy, "base", report)
        report = plan(bucket, "bucket", policy, old_naming=True)
    apply(bucket, "bucket", policy, "base", report)
    assert all("base-linux-cpu-" + p.rsplit("/", 1)[1] not in releases for p in paths)
    assert all("base-linux-cpu-" + p.rsplit("/", 1)[1] not in tags for p in paths)
    assert json.loads(bucket.data[index_key]) == [{"path": alias}]
    assert bucket.data[alias + "/base.tar.zst.001"] == b"abc"


@pytest.mark.parametrize("enabled", [False, None, "true", 1])
def test_engine_deletion_needs_explicit_boolean_enablement(
    retention_store, monkeypatch, tmp_path, enabled
):
    bucket, policy, paths, github = retention_store
    policy["engineDeletionEnabled"] = enabled
    path = "engine/ba724c0e9d6db6e0f5c701040132ce482dbf700e74d73fd441c5b5090a54cee5"
    bucket.data[path + "/engine.whl"] = b"old engine"
    if enabled is None:
        del policy["engineDeletionEnabled"]
    report = plan(bucket, "bucket", policy)
    before = deepcopy(bucket.data)
    assert path in report["keep"]
    assert report["approvedIncompleteDeletions"] == []
    assert report["engineDeletionEnabled"] is False
    assert [entry["path"] for entry in report["delete"]] == [paths[0]]
    with pytest.raises(ValueError, match="Engine deletion is disabled"):
        apply(bucket, "bucket", policy, "engine", report)
    assert bucket.data == before
    config = tmp_path / "retention.json"
    config.write_text(json.dumps(policy))
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "signed_retention.py",
            "--scope",
            "engine",
            "--config",
            str(config),
            "--output",
            str(output),
        ],
    )
    monkeypatch.setattr("publication.object_store", lambda: bucket)
    monkeypatch.setenv("R2_BUCKET", "bucket")
    signed_retention.main()
    assert json.loads(output.read_bytes())["engineDeletionEnabled"] is False
    assert all(bucket.data[key] == value for key, value in before.items())
    assert github["release"] is not None and github["tag"] is not None


def test_publication_lock_serializes_writers_and_releases_on_error(monkeypatch):
    bucket = MemoryBucket()
    key = "retention/publication-lock.json"
    now = [0.0]

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(retention.time, "sleep", advance)
    monkeypatch.setattr(retention.time, "monotonic", lambda: now[0])
    with pytest.raises(RuntimeError, match="publisher failed"):
        with publication_lock(bucket, "bucket"):
            with pytest.raises(RuntimeError, match="Publication lock is held"):
                with publication_lock(bucket, "bucket"):
                    pytest.fail("Second publisher acquired an occupied lock")
            assert json.loads(bucket.data[key])["owner"] is not None
            raise RuntimeError("publisher failed")
    assert json.loads(bucket.data[key]) == {"owner": None}
    with publication_lock(bucket, "bucket"):
        assert json.loads(bucket.data[key])["owner"] is not None
    assert json.loads(bucket.data[key]) == {"owner": None}


@pytest.mark.parametrize("release_at", [650, 14_390, None])
def test_publication_waits_for_a_healthy_long_writer_without_stealing(
    monkeypatch, release_at
):
    bucket = MemoryBucket()
    key = "retention/publication-lock.json"
    original = b'{"owner":"first-publisher"}'
    bucket.data[key] = original
    now = [0.0]

    def advance(seconds):
        assert bucket.data[key] == original
        now[0] += seconds
        if release_at is not None and now[0] >= release_at:
            bucket.data[key] = b'{"owner":null}'

    monkeypatch.setattr(retention.time, "sleep", advance)
    monkeypatch.setattr(retention.time, "monotonic", lambda: now[0])
    if release_at is None:
        with pytest.raises(RuntimeError, match="Publication lock is held"):
            with publication_lock(bucket, "bucket"):
                pytest.fail("A held publication lock must never be stolen")
        assert now[0] == 14_400
        assert bucket.data[key] == original
        assert bucket.writes == 0
    else:
        with publication_lock(bucket, "bucket"):
            assert json.loads(bucket.data[key])["owner"] not in (
                None,
                "first-publisher",
            )
            assert now[0] >= release_at
        assert json.loads(bucket.data[key]) == {"owner": None}


@pytest.mark.parametrize("contended_until", [650, None])
def test_publication_lock_bounds_conditional_write_contention(
    monkeypatch, contended_until
):
    bucket = MemoryBucket()
    now = [0.0]
    put = bucket.put_object

    def advance(seconds):
        assert 0 < seconds <= 10
        now[0] += seconds

    def contend(**kwargs):
        if contended_until is None or now[0] < contended_until:
            raise ClientError(
                {"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject"
            )
        return put(**kwargs)

    monkeypatch.setattr(retention.time, "sleep", advance)
    monkeypatch.setattr(retention.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(bucket, "put_object", contend)
    if contended_until is None:
        with pytest.raises(RuntimeError, match="Could not acquire publication lock"):
            with publication_lock(bucket, "bucket"):
                pytest.fail("Conditional write contention must not bypass the lock")
        assert now[0] == 14_400
        assert bucket.writes == 0
    else:
        with publication_lock(bucket, "bucket"):
            assert now[0] == 650
        assert json.loads(bucket.data["retention/publication-lock.json"]) == {
            "owner": None
        }


def add_tools_publication(bucket: MemoryBucket, number: int) -> tuple[dict, dict]:
    label = f"2026-10-{number:02d}-1.0.{number}"
    artifacts = []
    payloads = {}
    for name in sorted(retention.TOOLS_ARCHIVES):
        payload = f"{number}-{name}".encode()
        payloads[name] = payload
        artifacts.append(
            {
                "name": name,
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    manifest = {
        "format": "dinkster.tools/1",
        "repository": "Kosinkadink/Dinkster",
        "commit": f"{number:040x}",
        "version": f"1.0.{number}",
        "builtAt": f"2026-10-{number:02d}T00:00:00Z",
        "label": label,
        "artifacts": artifacts,
    }
    data = json.dumps(manifest, sort_keys=True).encode()
    publication_label = f"{label}-{hashlib.sha256(data).hexdigest()[:8]}"
    path = f"tools/{publication_label}"
    bucket.data[path + "/tools-manifest.json"] = data
    bucket.data.update(
        {path + "/" + name: payload for name, payload in payloads.items()}
    )
    checksums = {
        "tools-manifest.json": hashlib.sha256(data).hexdigest(),
        **{row["name"]: row["sha256"] for row in artifacts},
    }
    bucket.data[path + "/SHA256SUMS"] = "".join(
        f"{digest}  {name}\n" for name, digest in sorted(checksums.items())
    ).encode()
    index = {
        "label": publication_label,
        "sha256": checksums["tools-manifest.json"],
        "commit": manifest["commit"],
        "version": manifest["version"],
        "builtAt": manifest["builtAt"],
        "size": sum(
            len(data) for key, data in bucket.data.items() if key.startswith(path + "/")
        ),
        "path": path,
    }
    release = {
        "id": number + 1000,
        "tag_name": "tools-" + publication_label,
        "draft": False,
        "prerelease": True,
        "published_at": manifest["builtAt"],
    }
    return index, release


@pytest.fixture
def tools_retention_store(retention_store, monkeypatch):
    bucket, policy, _, github = retention_store
    indexes = []
    releases = []
    for number in range(1, 15):
        index, release = add_tools_publication(bucket, number)
        indexes.append(index)
        releases.append(release)
    bucket.data["tools/index.json"] = json.dumps(list(reversed(indexes))).encode()
    channel = read_channel(bucket.data["channels/nightly.json"])
    target = indexes[1]
    channel["tools"] = {
        "label": target["label"],
        "manifest": f"https://releases.dinkster.org/{target['path']}/tools-manifest.json",
        "sha256": target["sha256"],
        "release": f"https://releases.dinkster.org/{target['path']}",
    }
    bucket.data["channels/nightly.json"] = channel_json(channel)
    monkeypatch.setenv("R2_PUBLIC_BASE_URL", "https://releases.dinkster.org")
    monkeypatch.setattr(
        retention,
        "github_releases",
        lambda repository: (
            releases + ([github["release"]] if github["release"] else [])
        ),
    )
    pin = {
        "consumer": "Dinkster-Desktop",
        "repository": "Kosinkadink/Dinkster",
        "scope": "tools",
        "tag": releases[0]["tag_name"],
        "label": indexes[0]["label"],
        "identity": "sha256:" + indexes[0]["sha256"],
    }
    consumers = {"sources": {"desktop": "tools"}, "pins": [pin]}
    monkeypatch.setattr(retention, "consumer_pins", lambda: consumers)
    return bucket, policy, indexes, releases, consumers


@pytest.mark.parametrize("system", ["linux", "windows"])
@pytest.mark.parametrize("damage", [None, "intel", "displayName"])
def test_signed_report_validates_intel_identity_and_preserves_live_targets(
    tools_retention_store, system, damage
):
    bucket, policy, indexes, _, _ = tools_retention_store
    manifest = json.loads(
        (Path(__file__).parent / "fixtures/base/linux-cpu.json").read_bytes()
    )
    variant = "linux-intel" if system == "linux" else "win-intel"
    manifest.update(
        variant=variant,
        platform={"os": system, "arch": "x86_64"},
        intel={"minimumDriver": "1.18.40196" if system == "linux" else "32.0.101.8801"},
        displayName="Intel graphics",
    )
    payload = {
        key: value
        for key, value in manifest.items()
        if key not in {"id", "signature", "archive"}
    }
    payload["archive"] = {"format": "tar+zstd"}
    identity = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()
    )
    manifest["id"] = identity
    manifest["archive"]["parts"] = [
        {"filename": "base.tar.zst.001", "size": 3, "sha256": "a" * 64}
    ]
    if damage == "intel":
        manifest["intel"]["minimumDriver"] = "99.0.0"
    elif damage == "displayName":
        manifest["displayName"] = "Changed graphics"
    path = f"base/{variant}/{identity[7:]}"
    bucket.data[path + "/manifest.json"] = json.dumps(manifest).encode()
    bucket.data[path + "/extras.json"] = json.dumps(
        {"format": "dinkster.extras/1", "base": identity, "variant": variant}
    ).encode()
    bucket.data[path + "/base.tar.zst.001"] = b"abc"
    bucket.data[f"base/{variant}/index.json"] = json.dumps([{"path": path}]).encode()
    channel = read_channel(bucket.data["channels/nightly.json"])
    channel["base"][variant] = {
        "id": identity,
        "locations": [{"type": "mirror", "path": path + "/manifest.json"}],
    }
    bucket.data["channels/nightly.json"] = channel_json(channel)
    before = deepcopy(bucket.data)
    if damage:
        with pytest.raises(ValueError, match="Base identity mismatch"):
            plan(bucket, "bucket", policy, old_naming=True)
    else:
        report = plan(bucket, "bucket", policy, old_naming=True)
        assert path in report["keep"]
        assert report["baseVariants"][variant]["targets"] == [path]
        assert indexes[0]["path"] in report["keep"]
        assert report["tools"]["targets"] == [indexes[1]["path"]]
        assert indexes[2]["path"] in {entry["path"] for entry in report["delete"]}
        assert (
            report["channels"]["channels/nightly.json"]["base"][variant]["id"]
            == identity
        )
    assert bucket.data == before
    assert bucket.writes == 0


@pytest.mark.parametrize("interrupted", [None, "partial-delete", "index-write"])
def test_tools_retention_preserves_old_pinned_and_channel_publications(
    tools_retention_store, monkeypatch, interrupted
):
    bucket, policy, indexes, releases, consumers = tools_retention_store
    report = plan(bucket, "bucket", policy)
    pinned, channel, control = indexes[0], indexes[1], indexes[2]
    assert pinned["path"] in report["keep"]
    assert channel["path"] in report["tools"]["targets"]
    assert control["path"] in {entry["path"] for entry in report["delete"]}
    retained = {
        key: value
        for key, value in bucket.data.items()
        if key.startswith(pinned["path"] + "/") or key.startswith(channel["path"] + "/")
    }
    policy.update(
        toolsDeletionEnabled=True,
        toolsDeletionApproval="https://github.com/Kosinkadink/comfy-vibe-station/issues/633#issuecomment-1",
        toolsDryRunListing="https://github.com/Kosinkadink/comfy-vibe-station/issues/633#issuecomment-2",
    )

    def tag_api(args, **kwargs):
        tag = args[-1].rsplit("/", 1)[-1]
        return json.dumps(
            [{"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": "a" * 40}}]
        )

    def delete_api(args, **kwargs):
        if "/releases/" in args[-1]:
            identifier = int(args[-1].rsplit("/", 1)[-1])
            releases[:] = [
                release for release in releases if release["id"] != identifier
            ]

    monkeypatch.setattr(retention.subprocess, "check_output", tag_api)
    monkeypatch.setattr(retention.subprocess, "run", delete_api)
    if interrupted:
        bucket.fail_delete = interrupted == "partial-delete"
        bucket.fail_put = "tools/index.json" if interrupted == "index-write" else None
        with pytest.raises(RuntimeError):
            apply(bucket, "bucket", policy, "tools", report)
        assert "retention/tools-pending.json" in bucket.data
        report = plan(bucket, "bucket", policy)
    if interrupted == "partial-delete":
        before = deepcopy(bucket.data)
        assert control["path"] in report["keep"]
        assert control["path"] in {
            entry["path"] for entry in report["retainedIncompletePublications"]
        }
        with pytest.raises(ValueError, match="no longer safe"):
            apply(bucket, "bucket", policy, "tools", report)
        assert bucket.data == before
    else:
        apply(bucket, "bucket", policy, "tools", report)
        assert not any(key.startswith(control["path"] + "/") for key in bucket.data)
    assert all(bucket.data[key] == value for key, value in retained.items())
    assert releases[0]["tag_name"] == consumers["pins"][0]["tag"]
    assert (
        control["path"]
        in {row["path"] for row in json.loads(bucket.data["tools/index.json"])}
    ) == (interrupted == "partial-delete")


@pytest.mark.parametrize("damage", ["url", "hash", "label", "checksum"])
def test_tools_contract_refuses_invalid_channel_or_manifest(
    tools_retention_store, damage
):
    bucket, policy, indexes, _, _ = tools_retention_store
    if damage == "url":
        channel = read_channel(bucket.data["channels/nightly.json"])
        channel["tools"]["manifest"] = "https://example.invalid/tools/manifest.json"
        bucket.data["channels/nightly.json"] = channel_json(channel)
    elif damage == "checksum":
        bucket.data[indexes[0]["path"] + "/SHA256SUMS"] = b"invalid\n"
    else:
        channel = read_channel(bucket.data["channels/nightly.json"])
        channel["tools"][damage] = "invalid"
        bucket.data["channels/nightly.json"] = channel_json(channel)
    with pytest.raises(ValueError, match="[Tt]ools|Channel"):
        plan(bucket, "bucket", policy)


@pytest.mark.parametrize(
    "damage", ["engine", "base", "repository", "tag", "identity", "objects"]
)
def test_tools_pending_journal_refuses_cross_scope_or_changed_identity(
    tools_retention_store, damage
):
    bucket, policy, _, _, _ = tools_retention_store
    entry = next(
        row
        for row in plan(bucket, "bucket", policy)["delete"]
        if row["scope"] == "tools"
    )
    entry["objects"] = [
        {"Key": key, "Size": len(data), "ETag": hashlib.sha256(data).hexdigest()}
        for key, data in bucket.data.items()
        if key.startswith(entry["path"] + "/")
    ]
    scope = damage if damage in ("engine", "base") else "tools"
    if damage in ("repository", "tag", "identity"):
        entry[damage] = "invalid"
    elif damage == "objects":
        entry["objects"][0]["Key"] = "engine/unrelated/payload.zip"
    bucket.data[f"retention/{scope}-pending.json"] = json.dumps(
        {"delete": [entry]}
    ).encode()
    before = deepcopy(bucket.data)
    with pytest.raises(ValueError, match="pending journal"):
        plan(bucket, "bucket", policy)
    assert bucket.data == before


def test_tools_apply_refuses_changed_pin_and_preserves_pending_journal(
    tools_retention_store, monkeypatch
):
    bucket, policy, indexes, _, consumers = tools_retention_store
    policy.update(
        toolsDeletionEnabled=True,
        toolsDeletionApproval="https://github.com/Kosinkadink/comfy-vibe-station/issues/633#issuecomment-1",
        toolsDryRunListing="https://github.com/Kosinkadink/comfy-vibe-station/issues/633#issuecomment-2",
    )
    report = plan(bucket, "bucket", policy)
    control = indexes[2]
    before = deepcopy(bucket.data)
    changed = deepcopy(consumers)
    changed["sources"] = {"desktop": "changed"}
    changed["pins"] = [
        {
            **consumers["pins"][0],
            "tag": "tools-" + control["label"],
            "label": control["label"],
            "identity": "sha256:" + control["sha256"],
        }
    ]
    monkeypatch.setattr(retention, "consumer_pins", lambda: changed)
    with pytest.raises(ValueError, match="Consumer pins changed"):
        apply(bucket, "bucket", policy, "tools", report)
    assert bucket.data == before
    assert "retention/tools-pending.json" not in bucket.data


def test_desktop_tools_pin_replaces_its_legacy_engine_pin(
    monkeypatch, published_consumers
):
    label = "2026-11-05-1.2.3-a1b2c3d4"
    documents = {
        "Dinkster-Desktop": {
            "repository": "Kosinkadink/Dinkster",
            "commit": "a" * 40,
            "releaseTag": "tools-" + label,
            "label": label,
            "manifest": {
                "name": "tools-manifest.json",
                "size": 1,
                "sha256": "b" * 64,
            },
            "artifacts": [
                {"name": name, "size": 1, "sha256": "c" * 64}
                for name in retention.TOOLS_ARCHIVES
            ],
        },
        "Dinkster-Environments": {
            "format": "dinkster.consumer-pins/1",
            "consumers": {},
            "nonReleaseConsumers": {},
        },
        "Dinkster": {"linux-cpu": "d" * 64},
    }

    def read(args, **kwargs):
        repository = args[-1].split("/")[2]
        if repository == "dinkster-nodes":
            return published_consumers[0]
        return json.dumps(documents[repository]).encode()

    monkeypatch.setattr(retention.subprocess, "check_output", read)
    pins = retention.consumer_pins()["pins"]
    assert pins[0] == {
        "consumer": "Dinkster-Desktop",
        "repository": "Kosinkadink/Dinkster",
        "scope": "tools",
        "tag": "tools-" + label,
        "label": label,
        "identity": "sha256:" + "b" * 64,
    }


@pytest.fixture
def signed_store(retention_store, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from dinkster_supervisor import environment_channel_signatures as signatures

    bucket, policy, paths, github = retention_store
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    monkeypatch.setattr(
        signatures,
        "CHANNEL_KEYS",
        {"sha256:" + hashlib.sha256(public).hexdigest(): public},
    )
    payload = read_channel(bucket.data["channels/nightly.json"])
    for channel in ("stable", "nightly"):
        bucket.data[f"channels/{channel}.json"] = signatures.sign_channel(
            dict(payload, channel=channel), channel, key
        )
    return bucket, policy, paths, github, key


@pytest.fixture
def registry_inventory():
    return {
        "revision": {"web": {"commit": "a" * 40}, "scanner": {"commit": "b" * 40}},
        "complete": True,
        "totals": {"releases": 0, "candidates": 0, "activeInstalls": 0},
        "releases": [],
        "candidates": [],
        "activeInstalls": [],
    }


def test_registry_coverage_cannot_be_inferred_from_release_history(registry_inventory):
    for key in ("complete", "activeInstalls", "totals"):
        incomplete = registry_inventory.copy()
        del incomplete[key]
        with pytest.raises(ValueError, match="Incomplete deployed"):
            retention.registry_pins(incomplete)
    registry_inventory["totals"]["candidates"] = 1
    with pytest.raises(ValueError, match="Incomplete registry groups: candidates"):
        retention.registry_pins(registry_inventory)
    registry_inventory["revision"]["web"]["commit"] = None
    with pytest.raises(ValueError, match="Incomplete deployed"):
        retention.registry_pins(registry_inventory)


def test_rescan_keeps_its_frozen_target_only_while_unfinished(registry_inventory):
    candidate = {
        "count": 1,
        "kind": "rescan",
        "status": "queued",
        "bases": {},
        "scan_engine": {"commit": "e" * 40, "manifestDigest": "sha256:" + "f" * 64},
    }
    registry_inventory["candidates"] = [candidate]
    registry_inventory["totals"]["candidates"] = 1
    with pytest.raises(ValueError, match="rescan channel"):
        retention.registry_pins(registry_inventory)
    candidate["rescan_channel"] = "nightly"
    with pytest.raises(ValueError, match="rescan channel"):
        retention.registry_pins(registry_inventory)
    candidate["rescan_channel"] = None
    assert not retention.registry_pins(registry_inventory)
    candidate["rescan_channel"] = "stable"
    (pin,) = retention.registry_pins(registry_inventory)
    assert (pin["commit"], pin["identity"], pin["bases"]) == (
        "e" * 40,
        "sha256:" + "f" * 64,
        {},
    )
    candidate["status"] = "accepted"
    assert not retention.registry_pins(registry_inventory)
    candidate["status"] = "unknown"
    with pytest.raises(ValueError, match="candidate status"):
        retention.registry_pins(registry_inventory)


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "missing",
        "duplicate",
        "asset",
        "base",
        "registry",
        "commit",
        "lock",
        "implicit",
        "install",
        "install-lock",
        "install-engine",
    ],
)
def test_pack_and_registry_consumers_need_indexed_engine_and_older_base(
    base_retention_store, monkeypatch, damage, registry_inventory
):
    bucket, _, paths, alias, releases, _ = base_retention_store
    policy = json.loads((Path(__file__).parents[1] / "retention.json").read_bytes())
    policy["verifiedAliasPaths"] = [alias]
    policy["registryInventory"] = registry_inventory
    channel = read_channel(bucket.data["channels/nightly.json"])
    bucket.data["channels/stable.json"] = channel_json(
        dict(channel, channel="stable"), "stable"
    )
    index = json.loads(bucket.data["base/linux-cpu/index.json"])
    for row in index:
        row["id"] = json.loads(bucket.data[row["path"] + "/manifest.json"])["id"]
    identity = index[-1]["id"]
    if damage == "base":
        index[-1]["id"] = "sha256:" + "0" * 64
    bucket.data["base/linux-cpu/index.json"] = json.dumps(index).encode()
    wheel = "dinkster-1.0.0.dev2-py3-none-any.whl"
    sha = hashlib.sha256(b"payload").hexdigest()
    engine = {
        "repository": "Kosinkadink/Dinkster",
        "label": "2026-12-20-1.0.0.dev2",
        "version": "1.0.0.dev2",
        "commit": "c" * 40,
        "workerProtocol": 11,
        "workspaceWheels": [wheel],
        "artifacts": [{"name": wheel, "size": 7, "sha256": sha}],
        "dependencies": {"linux-cpu": {"base": identity}},
    }
    data = json.dumps(engine).encode()
    digest = hashlib.sha256(data).hexdigest()
    name = engine["label"] + "-" + digest[:8]
    tag, path = "main-" + name, "engine/" + name
    bucket.data[path + "/release-manifest.json"] = data
    bucket.data[path + "/" + wheel] = b"payload"
    bucket.data[path + "/SHA256SUMS"] = b"checksums"
    row = {k: engine[k] for k in ("version", "label", "commit")} | {
        "sha256": digest,
        "path": path,
    }
    bucket.data["engine/index.json"] = json.dumps(
        [row] * {"missing": 0, "duplicate": 2}.get(damage, 1)
    ).encode()
    releases[tag] = {
        "tag_name": tag,
        "id": 50,
        "prerelease": True,
        "draft": False,
        "assets": [
            {
                "name": wheel,
                "size": 7,
                "digest": "sha256:" + ("0" * 64 if damage == "asset" else sha),
            }
        ],
    }
    pins = [
        {
            "consumer": "nodes",
            "scope": "engine",
            "repository": "Kosinkadink/Dinkster",
            "tag": tag,
            "wheel": wheel,
        }
    ]
    if damage in (
        "registry",
        "commit",
        "lock",
        "implicit",
        "install",
        "install-lock",
        "install-engine",
    ):
        pins = []
        binding = {
            "commit": "d" * 40 if damage == "commit" else engine["commit"],
            "manifestDigest": "sha256:" + digest,
        }
        registry_inventory["releases"] = [
            {
                "count": 5,
                "state": "active",
                "scan_engine": dict(binding, commit="a" * 40),
                "bases": {"linux-cpu": "sha256:" + "f" * 64},
            },
            {
                "count": 1,
                "state": "active",
                "scan_engine": None,
                "bases": {"linux-cpu": identity},
            },
        ]
        registry_inventory["totals"].update(releases=6, candidates=2)
        registry_inventory["candidates"] = [
            {
                "count": 1,
                "kind": "rescan" if damage == "implicit" else "upload",
                "rescan_channel": "stable" if damage == "implicit" else None,
                "status": "accepted" if damage.startswith("install") else "retrying",
                "scan_engine": None if damage == "implicit" else binding,
                "bases": {}
                if damage == "implicit"
                else {
                    "linux-cpu": "sha256:" + "f" * 64 if damage == "lock" else identity
                },
            },
            {
                "count": 1,
                "kind": "upload",
                "status": "accepted",
                "scan_engine": None,
                "bases": {"linux-cpu": identity},
            },
        ]
        if damage.startswith("install"):
            registry_inventory["totals"]["activeInstalls"] = 1
            registry_inventory["activeInstalls"] = [
                {
                    "count": 1,
                    "engine": None if damage == "install-engine" else binding,
                    "bases": {}
                    if damage == "install-lock"
                    else {"linux-cpu": identity},
                }
            ]
    monkeypatch.setattr(retention, "consumer_pins", lambda **kw: {"pins": pins})
    if damage not in (None, "registry", "install"):
        reason = {
            "missing": "engine index row",
            "duplicate": "engine index row",
            "commit": "engine index row",
            "asset": "GitHub assets",
            "base": "indexed base",
            "lock": "indexed base",
            "implicit": "Missing explicit engine: registry/rescan",
            "install-engine": "Missing explicit engine: registry/install",
            "install-lock": "Missing active install bases",
        }[damage]
        with pytest.raises(ValueError, match=reason):
            plan(bucket, "bucket", policy)
    else:
        report = plan(bucket, "bucket", policy)
        assert not report["unresolvedConsumerPins"]
        assert {path, paths[0]} <= set(report["keep"])
        assert paths[1] not in report["keep"]
        if damage in ("registry", "install"):
            consumer = (
                "registry/install"
                if damage == "install"
                else "registry/upload:retrying"
            )
            assert [
                (p["consumer"], p["paths"]) for p in report["consumerProtection"]
            ] == [(consumer, [path]), (consumer, [paths[0]])]
    assert bucket.writes == 0


def test_mirror_report_cannot_delete_github_history(
    retention_store, monkeypatch, registry_inventory
):
    bucket, coupled, paths, github = retention_store
    policy = json.loads((Path(__file__).parents[1] / "retention.json").read_bytes())
    monkeypatch.setattr(retention, "consumer_pins", lambda **kw: {"pins": []})
    payload = read_channel(bucket.data["channels/nightly.json"])
    engine = payload["engine"]
    engine["release"] = "sha256:" + paths[0].split("/")[1]
    engine["locations"][0]["path"] = paths[0] + "/release-manifest.json"
    for name in ("stable", "nightly"):
        path = f"channels/{name}.json"
        bucket.data[path] = channel_json(dict(payload, channel=name), name)
    blocked = plan(bucket, "bucket", policy, old_naming=True)
    assert blocked["unresolvedConsumerPins"][0]["consumer"] == "registry"
    assert not blocked["delete"]
    policy["registryInventory"] = registry_inventory
    report = plan(bucket, "bucket", policy, old_naming=True)
    assert [entry["path"] for entry in report["delete"]] == [paths[1]]
    with pytest.raises(ValueError, match="Mirror reports"):
        apply(bucket, "bucket", coupled, "engine", report)
    assert github["release"] and bucket.writes == 0
    del bucket.data["channels/stable.json"]
    with pytest.raises(ValueError, match="both Stable and Nightly"):
        plan(bucket, "bucket", policy)


def test_signed_retention_plans_and_applies_authenticated_selection(signed_store):
    bucket, policy, paths, github, _ = signed_store
    before = deepcopy(bucket.data)
    report = signed_retention.plan(bucket, "bucket", policy)
    assert bucket.data == before and bucket.writes == 0
    assert report["keep"] == sorted([paths[1], "engine/unknown"])
    assert [row["path"] for row in report["delete"]] == [paths[0]]
    assert report["channelEnvelopes"] == {
        key: data.decode("ascii")
        for key, data in before.items()
        if key.startswith("channels/")
    }
    assert report["bucketBytes"] == sum(map(len, before.values()))
    signed_retention.apply(bucket, "bucket", policy, "engine", report)
    assert not any(key.startswith(paths[0] + "/") for key in bucket.data)
    assert all(
        bucket.data[key] == value
        for key, value in before.items()
        if key.startswith((paths[1] + "/", "channels/"))
    )
    assert github["release"] is None and github["tag"] is None


@pytest.mark.parametrize("invalid", ["unsigned", "tampered", "wrong-name", "untrusted"])
def test_signed_retention_refuses_unauthenticated_channels_before_writes(
    signed_store, invalid
):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from dinkster_supervisor.environment_channel_signatures import sign_channel
    from dinkster_supervisor.environment_state import EnvironmentError
    from dinkster_supervisor.security.signatures import canonical

    bucket, policy, _, _, _ = signed_store
    envelope = json.loads(bucket.data["channels/nightly.json"])
    if invalid == "unsigned":
        data = canonical({**envelope["signed"], "signature": None})
    elif invalid == "tampered":
        envelope["signed"]["base"] = {"linux-cpu": {}}
        data = canonical(envelope)
    elif invalid == "wrong-name":
        data = bucket.data["channels/stable.json"]
    else:
        data = sign_channel(envelope["signed"], "nightly", Ed25519PrivateKey.generate())
    bucket.data["channels/nightly.json"] = data
    before = deepcopy(bucket.data)
    with pytest.raises(EnvironmentError):
        signed_retention.plan(bucket, "bucket", policy)
    assert bucket.data == before and bucket.writes == 0


@pytest.mark.parametrize(
    "change", ["valid-move", "signature-only", "added", "removed", "report-fields"]
)
def test_signed_retention_rechecks_channel_evidence_before_any_apply_write(
    signed_store, change
):
    from dinkster_supervisor.environment_channel_signatures import sign_channel

    bucket, policy, _, github, key = signed_store
    report = signed_retention.plan(bucket, "bucket", policy)
    if change == "valid-move":
        payload = json.loads(bucket.data["channels/nightly.json"])["signed"]
        payload["minimumDesktopVersion"] = "99.0.0"
        bucket.data["channels/nightly.json"] = sign_channel(payload, "nightly", key)
    elif change == "signature-only":
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from dinkster_supervisor.security.signatures import canonical

        envelope = json.loads(bucket.data["channels/nightly.json"])
        extra = json.loads(
            sign_channel(envelope["signed"], "nightly", Ed25519PrivateKey.generate())
        )
        envelope["signatures"].extend(extra["signatures"])
        bucket.data["channels/nightly.json"] = canonical(envelope)
    elif change == "added":
        del report["channelEnvelopes"]["channels/stable.json"]
        del report["channels"]["channels/stable.json"]
    elif change == "removed":
        del bucket.data["channels/stable.json"]
    else:
        report["channels"]["channels/nightly.json"]["base"] = {"linux-cpu": {}}
    before = deepcopy(bucket.data)
    with pytest.raises(ValueError, match="Channels changed"):
        signed_retention.apply(bucket, "bucket", policy, "base", report)
    assert bucket.data == before and bucket.writes == 0
    assert github["release"] is not None and github["tag"] is not None


@pytest.mark.parametrize("channel_moves", [False, True])
def test_signed_retention_resume_authenticates_before_reusing_pending_deletions(
    signed_store, channel_moves
):
    from dinkster_supervisor.environment_channel_signatures import sign_channel

    bucket, policy, paths, github, key = signed_store
    report = signed_retention.plan(bucket, "bucket", policy)
    bucket.fail_delete = True
    with pytest.raises(RuntimeError, match="R2 deletion failed"):
        signed_retention.apply(bucket, "bucket", policy, "engine", report)
    assert "retention/engine-pending.json" in bucket.data
    if channel_moves:
        payload = json.loads(bucket.data["channels/nightly.json"])["signed"]
        payload["minimumDesktopVersion"] = "99.0.0"
        bucket.data["channels/nightly.json"] = sign_channel(payload, "nightly", key)
        before, writes = deepcopy(bucket.data), bucket.writes
        with pytest.raises(ValueError, match="Channels changed"):
            signed_retention.apply(bucket, "bucket", policy, "engine", report)
        assert bucket.data == before and bucket.writes == writes
    else:
        signed_retention.apply(bucket, "bucket", policy, "engine", report)
        assert "retention/engine-pending.json" not in bucket.data
        assert not any(name.startswith(paths[0] + "/") for name in bucket.data)
        assert github["release"] is None and github["tag"] is None


def test_signed_retention_cli_dry_run_keeps_signed_channels(
    signed_store, monkeypatch, tmp_path
):
    bucket, policy, paths, github, _ = signed_store
    config = tmp_path / "retention.json"
    config.write_text(json.dumps(policy))
    output = tmp_path / "report.json"
    monkeypatch.setattr("publication.object_store", lambda: bucket)
    monkeypatch.setenv("R2_BUCKET", "bucket")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "signed_retention.py",
            "--config",
            str(config),
            "--output",
            str(output),
            "--scope",
            "engine",
            "--dry-run",
        ],
    )
    before = deepcopy(bucket.data)
    signed_retention.main()
    report = json.loads(output.read_text())
    assert [row["path"] for row in report["delete"]] == [paths[0]]
    assert report["channelEnvelopes"]["channels/stable.json"] == before[
        "channels/stable.json"
    ].decode("ascii")
    assert all(bucket.data[key] == data for key, data in before.items())
    assert github["release"] is not None and github["tag"] is not None
