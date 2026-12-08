import re
import tomllib

import pytest

from verifier_kit import collect, config

PATCH = {"intake": "patch", "root": "/app", "baseline": "0123abc", "graded": ["src/**"]}


def test_defaults_follow_the_agents_user():
    non_root = config.from_mapping(PATCH, agent_user="agent")
    assert (non_root.stop, non_root.max_bytes, non_root.scale) == ("user", 64 * 2**20, "binary")
    assert config.from_mapping(PATCH).stop == "none"
    assert config.from_mapping({**PATCH, "stop": "all"}).stop == "all"
    assert config.from_mapping({"intake": "files", "root": "/out", "graded": ["**"]}).max_bytes == 2**30


@pytest.mark.parametrize(
    "change",
    [
        {"intake": "tarball"},
        {"root": "app"},
        {"root": "/"},
        {"baseline": "HEAD"},
        {"graded": []},
        {"graded": "src/**"},
        {"graded": ["src/$(id)"]},
        {"graded": ["../x"]},
        {"graded": ["/abs"]},
        {"scale": "likert"},
        {"on_deadline": "fault"},
        {"allow_symlinks": "no"},
        {"isolation": "containers"},
        {"stop": "user"},
        {"colour": "blue"},
        {"private_paths": ["/"]},
    ],
)
def test_invalid_settings_are_refused(change):
    with pytest.raises(config.ConfigError):
        config.from_mapping({**PATCH, **change})


def test_a_run_that_reaches_the_deadline_scores_zero_by_default():
    assert config.from_mapping(PATCH).on_deadline == "zero"
    assert config.from_mapping({**PATCH, "on_deadline": "error"}).on_deadline == "error"


def test_links_are_allowed_unless_the_task_refuses_them():
    assert config.from_mapping(PATCH).allow_symlinks is True
    assert config.from_mapping({**PATCH, "allow_symlinks": False}).allow_symlinks is False
    with pytest.raises(config.ConfigError):
        config.from_mapping({"allow_symlinks": False})


def test_the_deadline_defaults_to_a_little_below_the_verifiers_time_limit():
    """Without one, Harbor would stop a slow verifier before the grader could write any outcome."""
    assert config.from_mapping(PATCH).deadline_sec is None
    assert config.from_mapping(PATCH, verifier_timeout=3600).deadline_sec == 3540
    assert config.from_mapping(PATCH, verifier_timeout=60).deadline_sec == 30
    assert config.from_mapping({**PATCH, "deadline_sec": 100}, verifier_timeout=3600).deadline_sec == 100


def test_settings_round_trip_through_json(tmp_path):
    original = config.from_mapping(
        {
            **PATCH,
            "ignored": ["src/gen/**"],
            "snapshot": [{"service": "db", "command": "dump", "path": "/snap/db.sql"}],
        },
        agent_user="agent",
    )
    path = tmp_path / "verifier-kit.json"
    path.write_text(original.to_json())
    assert config.load(path) == original
    assert config.load(tmp_path / "absent.json", required=False) == config.Config()
    with pytest.raises(config.ConfigError, match="verify sync"):
        config.load(tmp_path / "absent.json")


def test_the_generated_block_is_valid_toml_with_one_root_hook():
    settings = config.from_mapping({**PATCH, "ignored": ["src/gen/**"]}, agent_user="agent")
    document = tomllib.loads(collect.render(settings))
    (hook,) = document["verifier"]["collect"]
    assert hook["user"] == "root" and hook["timeout_sec"] == 300.0
    assert document["artifacts"] == [{"source": config.ARTIFACTS_DIR}]
    script = hook["command"]
    assert "kill -STOP -1" in script and "kill -9" not in script and "user=agent" in script
    assert '":(glob)src/**" ":(glob,exclude)src/gen/**"' in script
    assert not re.search(r"@[A-Z]+@", script)


def test_git_add_is_given_the_graded_patterns_alone():
    """Several versions of Git leave new files out when an excluding pattern stands beside the graded ones."""
    settings = config.from_mapping({**PATCH, "ignored": ["**/*.pyd", "src/gen/**", "vendor"]}, agent_user="agent")
    script = collect.script(settings)
    (added,) = [line for line in script.splitlines() if line.lstrip().startswith("git add")]
    assert "exclude" not in added and added.strip() == 'git add -A --ignore-errors -- "$spec" >&2'
    (compared,) = [line for line in script.splitlines() if line.startswith("git diff")]
    assert compared.endswith(
        '-- ":(glob)src/**" ":(glob,exclude)**/*.pyd" ":(glob,exclude)src/gen/**" ":(glob,exclude)vendor" || exit 84'
    )
    # Only the patterns that name whole folders can be given to Git's exclude file without changing what they cover.
    assert collect.folders(settings.ignored) == ["/src/gen/**", "/vendor"]
    assert 'printf "%s\\n" "/src/gen/**" "/vendor" > "$GIT_DIR/info/exclude"' in script
    assert "info/exclude" not in collect.script(config.from_mapping({**PATCH, "ignored": ["**/*.pyd"]}))


def test_a_root_agent_is_not_stopped_unless_asked():
    script = collect.script(config.from_mapping(PATCH))
    assert "kill -STOP" not in script and "as_agent" not in script and '/bin/sh -c "want=patch; $inner"' in script
    assert "kill -STOP -1" in collect.script(config.from_mapping({**PATCH, "stop": "all"}))


def test_files_are_packed_by_the_kit_and_snapshots_declare_their_artifacts():
    settings = config.from_mapping(
        {
            "intake": "files",
            "root": "/app",
            "graded": ["src/**", "package.json", "docs/*.md"],
            "exclude": ["node_modules"],
            "snapshot": [
                {"service": "db", "command": "pg_dump app > /snap/db.sql", "path": "/snap/db.sql", "user": "postgres"}
            ],
        },
        agent_user="agent",
    )
    document = tomllib.loads(collect.render(settings))
    main, side = document["verifier"]["collect"]
    assert 'for entry in "docs" "package.json" "src"; do' in main["command"]
    assert 'tar -cf - $extra --exclude="node_modules" -- "$@"' in main["command"] and "cd /app " in main["command"]
    assert 'as_agent "$inner"' in main["command"] and "PATH=/usr/sbin:/usr/bin:/sbin:/bin\n" in main["command"]
    assert side == {
        "service": "db",
        "user": "postgres",
        "timeout_sec": 120.0,
        "command": "pg_dump app > /snap/db.sql\n",
    }
    assert document["artifacts"] == [{"source": config.ARTIFACTS_DIR}, {"source": "/snap/db.sql", "service": "db"}]
    assert "[[artifacts]]" not in collect.render(config.from_mapping(PATCH), frozenset({config.ARTIFACTS_DIR}))
    assert collect.render(config.from_mapping({})) == f"{collect.BEGIN}\n{collect.END}\n"


def test_a_single_file_is_its_own_kind():
    settings = config.from_mapping({"intake": "file", "root": "/app/out/answer.json"})
    script = collect.script(settings)
    assert "cd /app/out " in script and 'for entry in "answer.json"; do' in script
    assert '[ -f "answer.json" ] && [ ! -L "answer.json" ] || exit 90' in script
    for extra in ({"graded": ["*.json"]}, {"exclude": ["x"]}, {"ignored": ["x"]}):
        with pytest.raises(config.ConfigError):
            config.from_mapping({"intake": "file", "root": "/app/out/answer.json", **extra})
    with pytest.raises(config.ConfigError):
        config.from_mapping({**PATCH, "exclude": ["node_modules"]})
    with pytest.raises(config.ConfigError):
        config.from_mapping({"intake": "files", "root": "/app", "graded": ["**"], "exclude": ["a/b"]})


@pytest.mark.parametrize(
    ("patterns", "expected"),
    [
        (("sciqa/**", "reports/**", ".git/**"), [".git", "reports", "sciqa"]),
        (("src/**/*.ts", "src/app/**", "package.json"), ["package.json", "src"]),
        (("**/*.py", "src/**"), ["."]),
        (("out",), ["out"]),
        (("*.json",), ["."]),
    ],
)
def test_the_paths_packed_are_the_patterns_literal_prefixes(patterns, expected):
    assert collect.prefixes(patterns) == expected
