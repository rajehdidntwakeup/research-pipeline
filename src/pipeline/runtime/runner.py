"""Run a bounded literature-review extraction program and retain its evidence."""

import inspect
import json
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .evidence import Result, check_sources, extract_quotes, topic_keywords


class ExtractionPlan(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    keywords: Annotated[
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]],
        Field(min_length=1, max_length=64),
    ]


def _program(plan: ExtractionPlan) -> str:
    # JSON strings form a valid Python string list; ASCII encoding also keeps
    # every generated keyword on one source line.
    return (
        "KEYWORDS = " + json.dumps(plan.keywords, ensure_ascii=True) + "\n"
        "import json\nimport os\nfrom pathlib import Path\nimport random\n\n"
        + inspect.getsource(extract_quotes)
        + '\nrandom.seed(int(os.environ["RP_SEED"]))\n'
        'data = json.loads(Path("/input/input.json").read_text(encoding="utf-8"))\n'
        'result = extract_quotes(data["pages"], data["source_ids"], KEYWORDS)\n'
        'payload = json.dumps(result).encode("utf-8")\n'
        'if len(payload) > 8 * 1024 * 1024:\n'
        '    raise ValueError("result exceeds 8 MiB")\n'
        'output = Path("/output/result.json")\n'
        'output.write_bytes(payload)\n'
        'print(output.read_text(encoding="utf-8"))\n'
    )


def generate_program(runtime, brief: dict, pages: list[dict]) -> str:
    """Compile a schema-checked keyword plan into the fixed, offline extractor."""
    fallback = ExtractionPlan(keywords=topic_keywords(brief)[:64])
    plan = runtime.generate(
        "experiment_code",
        "Select literal search terms for extracting exact source sentences about this brief. "
        "Include synonyms and negative findings. Supply only the keyword list.",
        json.dumps({"question": brief["question"], "topic": brief["topic"],
                    "keywords": fallback.keywords}, ensure_ascii=False),
        ExtractionPlan,
        lambda: fallback,
    )
    keywords = list(dict.fromkeys(fallback.keywords + plan.keywords))[:64]
    return _program(ExtractionPlan(keywords=keywords))


def _docker_attempt(runtime, inputs: Path, attempt_dir: Path, seed: int):
    import docker
    from requests.exceptions import Timeout

    with closing(docker.from_env()) as client:
        container = client.containers.create(
            runtime.config.docker_image,
            entrypoint=["python", "-I", "-B", "/input/experiment.py"],
            command=[],
            environment={"RP_SEED": str(seed)},
            volumes={str(inputs.resolve()): {"bind": "/input", "mode": "ro"}},
            tmpfs={"/output": "rw,noexec,nosuid,nodev,size=16m,mode=1777"},
            network_mode="none", read_only=True, cap_drop=["ALL"],
            security_opt=["no-new-privileges"], user="65534:65534",
            mem_limit="256m", nano_cpus=1_000_000_000, pids_limit=64,
            log_config=docker.types.LogConfig(type="json-file",
                                              config={"max-size": "12m", "max-file": "1"}),
        )
        try:
            container.start()
            try:
                status = container.wait(timeout=60 * runtime.config.subagent_timeout_min)
            except Timeout as error:
                container.kill()
                (attempt_dir / "stdout.log").write_bytes(container.logs(stdout=True, stderr=False))
                (attempt_dir / "stderr.log").write_bytes(container.logs(stdout=False, stderr=True))
                raise TimeoutError("experiment exceeded its wall-clock deadline") from error
            # The extractor echoes its result.json before exit. This preserves
            # the tmpfs output without exposing host paths to sandbox writes.
            payload = container.logs(stdout=True, stderr=False)
            (attempt_dir / "stdout.log").write_bytes(payload)
            (attempt_dir / "stderr.log").write_bytes(container.logs(stdout=False, stderr=True))
            if status["StatusCode"]:
                return None, status["StatusCode"]
            if len(payload) > 8 * 1024 * 1024 + 1:
                raise ValueError("result exceeds 8 MiB")
            return Result.model_validate_json(payload), 0
        finally:
            container.remove(force=True)


def run_attempt(runtime, brief: dict, pages: list[dict], attempt_dir: Path, seed: int,
                program: str, dry_run: bool) -> tuple[Result | None, int]:
    attempt_dir.mkdir(parents=True, exist_ok=True)
    result_path = attempt_dir / "result.json"
    result_path.unlink(missing_ok=True)
    (attempt_dir / "seed.json").write_text(json.dumps({"seed": seed}), encoding="utf-8")
    stdout = attempt_dir / "stdout.log"
    stderr = attempt_dir / "stderr.log"
    stdout.write_bytes(b"")
    stderr.write_bytes(b"")
    try:
        # Validate resumed program files as strictly as freshly compiled ones.
        first_line = program.partition("\n")[0].removeprefix("KEYWORDS = ")
        plan = ExtractionPlan(keywords=json.loads(first_line))
        if program != _program(plan):
            raise ValueError("experiment program differs from the registered extractor")
        if dry_run:
            result = Result.model_validate(extract_quotes(pages, brief["source_ids"], plan.keywords))
        else:
            if runtime.config.runner == "api":
                stderr.write_text("Hosted execution cannot enforce the hard token budget. "
                                  "Select the Docker runner.\n", encoding="utf-8")
                return None, 69
            with tempfile.TemporaryDirectory() as temp:
                inputs = Path(temp) / "input"
                inputs.mkdir()
                # The non-root container process needs access on POSIX hosts.
                inputs.chmod(0o755)
                scoped_pages = [p for p in pages if p["source_id"] in brief["source_ids"]]
                (inputs / "input.json").write_text(
                    json.dumps({"pages": scoped_pages, "source_ids": brief["source_ids"]}),
                    encoding="utf-8",
                )
                (inputs / "experiment.py").write_text(program, encoding="utf-8")
                result, code = _docker_attempt(runtime, inputs, attempt_dir, seed)
                if code:
                    return None, code
        check_sources(result, brief, pages)
        result_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        return result, 0
    except Exception as error:
        # A failed attempt is data for the orchestrator's obstacle ledger.
        with stderr.open("a", encoding="utf-8") as log:
            log.write(f"\n{type(error).__name__}: {error}\n")
        return None, 124 if isinstance(error, TimeoutError) else 1
