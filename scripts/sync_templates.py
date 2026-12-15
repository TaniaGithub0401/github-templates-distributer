#!/usr/bin/env python3
"""Synchronize shared templates with GitHub repositories."""

from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import re
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
import subprocess

DEPENDENCY_MARKER = "# TEMPLATE_DEPENDENCY_INPUT"


def get_target_repository():
    """Identify the GitHub repository from its Git remote."""
    repository = os.environ.get("TARGET_REPOSITORY")
    if repository:
        return repository

    remote = subprocess.check_output(
        ["git", "remote", "get-url", "origin"],
        text=True,
    ).strip()

    match = re.search(r"github\.com[:/]([^/]+)/([^/\s]+)", remote)
    if not match:
        raise ValueError(f"Cannot identify repository: {remote}")

    owner, repo = match.groups()
    return f"{owner}/{repo.removesuffix('.git')}"


def load_config(path):
    """Load template definitions and profiles."""
    with path.open(encoding="utf-8") as file:
        return YAML(typ="safe").load(file)


def parse_selection(value):
    """Parse comma-separated template or profile names."""
    return {item.strip() for item in value.split(",") if item.strip()}


def resolve_profile(name, profiles, visited=None):
    """Resolve a profile and all its included profiles."""
    if visited is None:
        visited = set()

    if name not in profiles:
        raise ValueError(f"Unknown profile: {name}")

    if name in visited:
        raise ValueError(f"Circular profile dependency: {name}")

    visited.add(name)

    profile = profiles[name]
    selected = set(profile.get("templates", []))

    for included in profile.get("includes", []):
        selected.update(resolve_profile(included, profiles, visited))

    visited.remove(name)

    return selected


def list_available(config, category):
    """Display available templates or resolved profiles."""
    if category == "templates":
        print("Available templates:\n")

        for name in sorted(config["templates"]):
            print(f"  {name}")

    elif category == "profiles":
        print("Available profiles:\n")

        profiles = config.get("profiles", {})

        for name in sorted(profiles):
            templates = sorted(resolve_profile(name, profiles))

            print(f"  {name} ({len(templates)} templates):")

            for template in templates:
                print(f"    - {template}")

            print()


def select_templates(config):
    """Resolve selected templates and profiles."""
    selected = parse_selection(os.environ.get("TEMPLATE_TEMPLATES", ""))
    profiles = parse_selection(os.environ.get("TEMPLATE_PROFILES", ""))

    if not selected and not profiles:
        raise ValueError("At least one template or profile is required")

    available_profiles = config.get("profiles", {})

    for profile in profiles:
        selected.update(resolve_profile(profile, available_profiles))

    unknown = selected - config["templates"].keys()
    if unknown:
        raise ValueError(f"Unknown templates: {sorted(unknown)}")

    print(f"Selected templates: {', '.join(sorted(selected))}")

    return selected


def read_yaml(path):
    """Read a GitHub workflow while retaining its YAML structure."""
    yaml = YAML()
    yaml.preserve_quotes = True

    with path.open(encoding="utf-8") as file:
        return yaml.load(file)


def find_existing_workflows(template, target_dir):
    """Find workflows using the configured reusable workflow."""
    workflow_dir = target_dir / ".github/workflows"
    reusable = template["detect_by"]
    matches = []

    if not workflow_dir.is_dir():
        return matches

    for path in sorted(workflow_dir.iterdir()):
        if not path.is_file() or path.suffix not in (".yml", ".yaml"):
            continue

        data = read_yaml(path)
        if not isinstance(data, dict):
            continue

        for job_name, job in (data.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue

            uses = job.get("uses", "")
            if isinstance(uses, str) and uses.startswith(reusable + "@"):
                matches.append((path, job_name))

    return matches


def get_dependency_input(job, allowed):
    """Identify the single dependency source used by a job."""
    inputs = job.get("with") or {}

    found = {
        key: inputs[key]
        for key in allowed
        if key in inputs and inputs[key] is not None
    }

    if len(found) != 1:
        raise ValueError(
            f"Expected exactly one dependency input, found: {found}"
        )

    key, value = next(iter(found.items()))

    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid dependency input: {key}={value}")

    return key, value


def synchronize_mapping(existing, central, protected=()):
    """Apply central values with minimal edits, preserving selected local keys.

    Existing nodes are left untouched when their values already agree. This
    helps preserve quotes, comments, and formatting in unchanged sections.
    """
    protected = set(protected)
    changed = False

    for key in list(existing):
        if key not in central and key not in protected:
            del existing[key]
            changed = True

    for key, value in central.items():
        if key in protected:
            continue

        if key not in existing:
            existing[key] = value
            changed = True
        elif isinstance(existing[key], dict) and isinstance(value, dict):
            changed |= synchronize_mapping(existing[key], value)
        elif existing[key] != value:
            existing[key] = value
            changed = True

    return changed


def merge_missing_mapping(existing, central):
    """Add missing central values without changing existing local values."""
    changed = False

    for key, value in central.items():
        if key not in existing:
            if isinstance(existing, CommentedMap) and len(existing) > 0:
                existing.insert(len(existing) - 1, key, deepcopy(value))
            else:
                existing[key] = deepcopy(value)

            changed = True

        elif isinstance(existing[key], dict) and isinstance(value, dict):
            changed |= merge_missing_mapping(existing[key], value)

    return changed


def merge_keyed_list(
    existing,
    central,
    key,
    preserve=(),
    merge_preserve_existing=(),
    merge_lists_by=None,
    path=(),
):
    """Merge list items using a configurable identity key."""
    changed = False
    existing_items = {}

    for item in existing:
        if not isinstance(item, dict) or key not in item:
            raise ValueError(
                f"Expected list item with key '{key}' at: "
                f"{'.'.join(path)}"
            )

        identity = item[key]

        if not isinstance(identity, str):
            raise ValueError(
                f"Expected string identity at: {'.'.join(path)}"
            )

        if identity in existing_items:
            raise ValueError(
                f"Duplicate list identity: {identity}"
            )

        existing_items[identity] = item

    central_identities = set()

    for item in central:
        if not isinstance(item, dict) or key not in item:
            raise ValueError(
                f"Expected list item with key '{key}' at: "
                f"{'.'.join(path)}"
            )

        identity = item[key]

        if not isinstance(identity, str):
            raise ValueError(
                f"Expected string identity at: {'.'.join(path)}"
            )

        if identity in central_identities:
            raise ValueError(
                f"Duplicate central list identity: {identity}"
            )

        central_identities.add(identity)

        if identity not in existing_items:
            new_item = deepcopy(item)

            # Validate nested structures before adding new items.
            merge_mapping(
                new_item,
                item,
                preserve=preserve,
                merge_preserve_existing=merge_preserve_existing,
                path=path,
                merge_lists_by=merge_lists_by,
            )

            existing.append(new_item)
            changed = True

        else:
            changed |= merge_mapping(
                existing_items[identity],
                item,
                preserve=preserve,
                merge_preserve_existing=merge_preserve_existing,
                path=path,
                merge_lists_by=merge_lists_by,
            )

    return changed


def merge_mapping(
    existing,
    central,
    preserve=(),
    merge_preserve_existing=(),
    path=(),
    merge_lists_by=None,
):
    """Merge central values while respecting local preservation rules."""

    merge_lists_by = merge_lists_by or {}
    protected = {tuple(item.split(".")) for item in preserve}
    preserve_existing = {
        tuple(item.split(".")) for item in merge_preserve_existing
    }

    changed = False

    for key, value in central.items():
        current_path = path + (str(key),)

        # Preserve this section completely.
        if current_path in protected:
            if key not in existing:
                existing[key] = deepcopy(value)
                changed = True
            continue

        # Keep existing values, but add missing central values.
        if current_path in preserve_existing:
            if key not in existing:
                existing[key] = deepcopy(value)
                changed = True
            elif isinstance(existing[key], dict) and isinstance(value, dict):
                changed |= merge_missing_mapping(existing[key], value)
            else:
                raise ValueError(
                    f"Expected YAML mapping at: {'.'.join(current_path)}"
                )
            continue

        # Merge configured lists using their identity keys.
        list_key = merge_lists_by.get(".".join(current_path))

        if list_key is not None:
            if not isinstance(value, list):
                raise ValueError(
                    f"Expected central list at: "
                    f"{'.'.join(current_path)}"
                )

            if key not in existing:
                existing[key] = []
                changed = True

            if not isinstance(existing[key], list):
                raise ValueError(
                    f"Expected local list at: "
                    f"{'.'.join(current_path)}"
                )

            changed |= merge_keyed_list(
                existing[key],
                value,
                list_key,
                preserve=preserve,
                merge_preserve_existing=merge_preserve_existing,
                merge_lists_by=merge_lists_by,
                path=current_path,
            )

        # Normal merge: central values take priority.
        elif key not in existing:
            new_value = deepcopy(value)

            if isinstance(new_value, dict) and merge_lists_by:
                merge_mapping(
                    new_value,
                    value,
                    preserve=preserve,
                    merge_preserve_existing=merge_preserve_existing,
                    path=current_path,
                    merge_lists_by=merge_lists_by,
                )

            existing[key] = new_value
            changed = True

        elif isinstance(existing[key], dict) and isinstance(value, dict):
            changed |= merge_mapping(
                existing[key],
                value,
                preserve,
                merge_preserve_existing,
                current_path,
                merge_lists_by=merge_lists_by,
            )

        elif existing[key] != value:
            existing[key] = deepcopy(value)
            changed = True
    return changed


def render_merge_workflow(source, existing_path, job_name, template):
    """Merge a reusable workflow with its central template."""
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)

    central = read_yaml(source)
    existing = read_yaml(existing_path)

    if not isinstance(central, dict) or not isinstance(existing, dict):
        raise ValueError("Workflow must be a YAML mapping")

    reusable = template["detect_by"] + "@"

    central_jobs = [
        (name, job)
        for name, job in (central.get("jobs") or {}).items()
        if isinstance(job, dict)
        and isinstance(job.get("uses"), str)
        and job["uses"].startswith(reusable)
    ]

    if len(central_jobs) != 1:
        raise ValueError(f"Expected one reusable job in {source}")

    central_job_name, central_job = central_jobs[0]
    existing_job = existing["jobs"][job_name]

    preserve = template.get("sync", {}).get("preserve", [])
    merge_preserve_existing = template.get("sync", {}).get(
        "merge_preserve_existing", []
    )
    # Match preserved job paths to the actual job name in the target.
    preserve = [
        (
            f"jobs.{job_name}.{item[len('jobs.' + central_job_name + '.'):]}"
            if item.startswith(f"jobs.{central_job_name}.")
            else item
        )
        for item in preserve
    ]

    merge_preserve_existing = [
        (
            f"jobs.{job_name}.{item[len('jobs.' + central_job_name + '.'):]}"
            if item.startswith(f"jobs.{central_job_name}.")
            else item
        )
        for item in merge_preserve_existing
    ]
    changed = False

    # Synchronize top-level fields, excluding the jobs mapping.
    central_top_level = {
        key: value for key, value in central.items() if key != "jobs"
    }

    changed |= merge_mapping(
        existing,
        central_top_level,
        preserve,
        merge_preserve_existing,
    )

    # Update only the matched reusable job.
    changed |= merge_mapping(
        existing_job,
        central_job,
        preserve,
        merge_preserve_existing,
        ("jobs", job_name),
    )

    if not changed:
        return existing_path.read_bytes()

    output = StringIO()
    yaml.dump(existing, output)
    return output.getvalue().encode("utf-8")


def render_workflow(source, existing_path, job_name, template):
    """Synchronize common fields while preserving local workflow settings."""
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)

    source_text = source.read_text(encoding="utf-8")
    if source_text.count(DEPENDENCY_MARKER) != 1:
        raise ValueError(f"Missing or duplicate dependency marker: {source}")

    # Remove the dependency marker and optional template-only hints.
    pattern = (
        r"^[ \t]*# TEMPLATE_DEPENDENCY_INPUT[ \t]*(?:\n|$)"
        r"(?:"
        r"[ \t]*# TEMPLATE_OPTIONS_START[ \t]*\n"
        r"(?:[ \t]*#.*\n)*?"
        r"[ \t]*# TEMPLATE_OPTIONS_END[ \t]*(?:\n|$)"
        r")?"
    )

    source_text, replacements = re.subn(
        pattern,
        "",
        source_text,
        count=1,
        flags=re.MULTILINE,
    )

    if replacements != 1:
        raise ValueError(f"Missing or invalid dependency marker: {source}")

    central = yaml.load(source_text)
    existing = read_yaml(existing_path)

    if not isinstance(central, dict) or not isinstance(existing, dict):
        raise ValueError("Workflow must be a YAML mapping")

    reusable = template["detect_by"] + "@"
    central_jobs = [
        job
        for job in (central.get("jobs") or {}).values()
        if isinstance(job, dict)
        and isinstance(job.get("uses"), str)
        and job["uses"].startswith(reusable)
    ]
    if len(central_jobs) != 1:
        raise ValueError(f"Expected one matching reusable job: {source}")

    central_job = central_jobs[0]
    existing_job = existing["jobs"][job_name]
    input_key, input_value = get_dependency_input(
        existing_job, template["dependency_inputs"]
    )

    # Derive the desired inputs from the central template,
    # with local overrides.
    central_inputs = central_job.get("with") or CommentedMap()
    for candidate in template["dependency_inputs"]:
        central_inputs.pop(candidate, None)
    central_inputs.insert(0, input_key, input_value)

    # Set the Dependency-Track project type based on the dependency input.
    if "dependency-track-project-name" in central_inputs:
        project_type = (
            "container" if input_key == "dockerfile" else "application"
        )
        central_inputs["dependency-track-project-name"] = (
            "${{ github.event.repository.name }}-" + project_type
        )

    existing_inputs = existing_job.get("with") or {}
    for key in template.get("preserve_inputs", []):
        if key in existing_inputs:
            central_inputs[key] = existing_inputs[key]
    central_job["with"] = central_inputs

    changed = False

    # The central template controls triggers and other common top-level fields.
    # The existing workflow keeps its human-readable name and job identities.
    for key, value in central.items():
        if key in ("name", "jobs"):
            continue
        if key not in existing:
            existing[key] = value
            changed = True
        elif isinstance(existing[key], dict) and isinstance(value, dict):
            changed |= synchronize_mapping(existing[key], value)
        elif existing[key] != value:
            existing[key] = value
            changed = True

    # A removed top-level trigger is intentional:
    # the central template owns 'on'.
    if "on" not in central and "on" in existing:
        del existing["on"]
        changed = True

    # Only the matched reusable job is managed; other jobs stay untouched.
    changed |= synchronize_mapping(existing_job, central_job)

    # Do not reserialize unchanged files just to normalize their formatting.
    if not changed:
        return existing_path.read_bytes()
    output = StringIO()
    yaml.dump(existing, output)
    return output.getvalue().encode("utf-8")


def render_merge_file(source, destination, template):
    """Merge a structured file while preserving local settings."""
    suffix = destination.suffix.lower()
    destination_exists = destination.is_file()

    if suffix in (".yml", ".yaml"):
        central = read_yaml(source)
        existing = (
            read_yaml(destination)
            if destination_exists
            else deepcopy(central)
        )

    elif suffix == ".json":
        central = json.loads(source.read_text(encoding="utf-8"))
        existing = (
            json.loads(destination.read_text(encoding="utf-8"))
            if destination_exists
            else deepcopy(central)
        )

    else:
        raise ValueError(f"Unsupported file format: {destination}")

    if not isinstance(central, dict) or not isinstance(existing, dict):
        raise ValueError(f"Expected mapping in: {destination}")

    sync = template.get("sync", {})

    changed = merge_mapping(
        existing,
        central,
        preserve=sync.get("preserve", []),
        merge_preserve_existing=sync.get(
            "merge_preserve_existing", []
        ),
        merge_lists_by=sync.get("merge_lists_by", {}),
    )

    # Keep the original template formatting when creating a file.
    if not destination_exists:
        return source.read_bytes()

    if not changed:
        return destination.read_bytes()

    if suffix == ".json":
        return (
            json.dumps(existing, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.explicit_start = (
        destination.read_text(encoding="utf-8")
        .splitlines()[0].strip() == "---"
    )

    output = StringIO()
    yaml.dump(existing, output)

    return output.getvalue().encode("utf-8")


def write_template(destination, content):
    """Write files only when their content differs."""
    if destination.is_file() and destination.read_bytes() == content:
        print(f"Unchanged: {destination}")
        return

    if destination.exists() and not destination.is_file():
        raise ValueError(f"Destination is not a file: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)

    print(f"Updated: {destination}")


def find_custom_workflows(target_dir, actions):
    """Find workflows that directly use the specified GitHub Actions."""
    yaml = YAML(typ="safe")
    workflows_dir = target_dir / ".github" / "workflows"
    found = []

    if not workflows_dir.is_dir():
        return found

    for path in sorted(workflows_dir.iterdir()):
        if path.suffix not in (".yml", ".yaml"):
            continue

        with path.open(encoding="utf-8") as file:
            workflow = yaml.load(file)

        if not isinstance(workflow, dict):
            continue

        jobs = workflow.get("jobs", {})

        if not isinstance(jobs, dict):
            continue

        for job in jobs.values():
            if not isinstance(job, dict):
                continue

            for step in job.get("steps", []):
                if not isinstance(step, dict):
                    continue

                uses = step.get("uses", "")

                if isinstance(uses, str) and any(
                    uses.startswith(action + "@") for action in actions
                ):
                    found.append(path)
                    break
            else:
                continue

            break

    return found


def synchronize_templates(selected, config, templates_dir):
    """Synchronize selected templates with the target repository."""
    target_dir = Path.cwd().resolve()
    templates_dir = templates_dir.resolve()

    for name in sorted(selected):
        template = config["templates"][name]
        if not template.get("enabled", True):
            print(f"Skipped (template disabled): {name}")
            continue

        source = (templates_dir / template["source"]).resolve()

        if not source.is_relative_to(templates_dir):
            raise ValueError(f"Invalid source path: {name}")

        if not source.is_file():
            if template.get("optional", False):
                print(
                    f"Skipped optional template "
                    f"(source not found): {template['source']}"
                )
                continue

            raise FileNotFoundError(f"Template source not found: {source}")

        sync = template.get("sync", {})
        strategy = sync.get("strategy")

        # Replace existing workflows with the central template.
        if strategy == "replace":
            custom_actions = sync.get("detect_existing", [])

            if custom_actions:
                custom_workflows = find_custom_workflows(
                    target_dir, custom_actions
                )

                if custom_workflows:
                    for path in custom_workflows:
                        print(
                            f"Skipped (custom workflow detected): "
                            f"{name} -> {path.relative_to(target_dir)}"
                        )
                    continue

            if "detect_by" in template:
                workflows = find_existing_workflows(template, target_dir)

                if sync.get("match_destination", False):
                    expected_destination = (
                        target_dir / template["destination"]
                    ).resolve()

                    workflows = [
                        (path, job_name)
                        for path, job_name in workflows
                        if path.resolve() == expected_destination
                    ]

                if not workflows:
                    print(
                        "Skipped (no matching reusable workflow found): "
                        f"{name}"
                    )
                    continue

                paths = [path for path, _ in workflows]
                if len(paths) != len(set(paths)):
                    raise ValueError(
                        f"Multiple matching jobs in one file: {name}"
                    )

                for path, job_name in workflows:
                    destination = path.resolve()

                    if not destination.is_relative_to(target_dir):
                        raise ValueError(f"Invalid destination: {destination}")

                    existing = read_yaml(destination)
                    jobs = existing.get("jobs", {})

                    if not isinstance(jobs, dict) or set(jobs) != {job_name}:
                        raise ValueError(
                            f"Refusing to replace workflow with additional "
                            f"jobs: {destination}"
                        )

                    write_template(destination, source.read_bytes())

                continue

            # Templates identified by a fixed destination.
            destination = (target_dir / template["destination"]).resolve()

            if not destination.is_relative_to(target_dir):
                raise ValueError(f"Invalid destination: {destination}")

            if not destination.exists():
                print(f"Skipped (workflow does not exist): {name}")
                continue

            existing = read_yaml(destination)
            central = read_yaml(source)

            if not isinstance(existing, dict) or not isinstance(central, dict):
                raise ValueError(f"Invalid workflow: {destination}")

            existing_jobs = existing.get("jobs") or {}
            central_jobs = central.get("jobs") or {}

            if (
                not isinstance(existing_jobs, dict)
                or not isinstance(central_jobs, dict)
                or set(existing_jobs) != set(central_jobs)
                or any(
                    not isinstance(existing_jobs[job], dict)
                    or not isinstance(central_jobs[job], dict)
                    or existing_jobs[job].get("uses")
                    != central_jobs[job].get("uses")
                    for job in central_jobs
                )
            ):
                raise ValueError(
                    f"Refusing to replace customized workflow: {destination}"
                )

            write_template(destination, source.read_bytes())
            continue

        # Merge central values while preserving configured local settings.
        if strategy == "merge":
            workflows = find_existing_workflows(template, target_dir)

            if not workflows:
                print(f"Skipped (no matching reusable workflow found): {name}")
                continue

            paths = [path for path, _ in workflows]
            if len(paths) != len(set(paths)):
                raise ValueError(f"Multiple matching jobs in one file: {name}")

            for path, job_name in workflows:
                destination = path.resolve()

                if not destination.is_relative_to(target_dir):
                    raise ValueError(f"Invalid destination: {destination}")

                content = render_merge_workflow(
                    source, destination, job_name, template
                )

                write_template(destination, content)

            continue

        # Synchronize workflows with repository-specific dependency inputs.
        if strategy == "parameterized":
            workflows = find_existing_workflows(template, target_dir)

            if not workflows:
                print(f"Skipped (no matching reusable workflow found): {name}")
                continue

            paths = [path for path, _ in workflows]
            if len(paths) != len(set(paths)):
                raise ValueError(f"Multiple matching jobs in one file: {name}")

            for path, job_name in workflows:
                destination = path.resolve()

                if not destination.is_relative_to(target_dir):
                    raise ValueError(f"Invalid destination: {destination}")

                content = render_workflow(
                    source, destination, job_name, template
                )

                write_template(destination, content)

            continue

        # Create, replace or merge regular files.
        if strategy in ("file", "merge-file"):
            destination = (
                target_dir / template["destination"]
            ).resolve()

            if not destination.is_relative_to(target_dir):
                raise ValueError(f"Invalid destination: {destination}")

            if destination.exists() and not destination.is_file():
                raise ValueError(
                    f"Destination is not a file: {destination}"
                )

            if strategy == "merge-file":
                content = render_merge_file(
                    source, destination, template
                )
            else:
                content = source.read_bytes()

            write_template(destination, content)
            continue

        raise ValueError(
            f"Unknown synchronization strategy for {name}: {strategy}"
        )


def main():
    config_path = Path(os.environ["CONFIG_PATH"])
    config = load_config(config_path)

    list_mode = os.environ.get("LIST_MODE")

    if list_mode:
        if list_mode not in ("templates", "profiles"):
            raise ValueError(f"Unknown list mode: {list_mode}")

        list_available(config, list_mode)
        return

    templates_dir = Path(os.environ["TEMPLATES_DIR"])

    print(f"Processing repository: {get_target_repository()}")

    selected = select_templates(config)
    synchronize_templates(selected, config, templates_dir)


if __name__ == "__main__":
    main()
