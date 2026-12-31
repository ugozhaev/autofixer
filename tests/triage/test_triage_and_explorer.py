from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.messengers.channels import ChannelMatcher, ChatChannelRule
from autofixer.triage.classifier import TaskClassifier
from autofixer.workflows.stages import merge_triage_description, parse_ticket_triage
from autofixer.vcs.workspace import git_run


def _init_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", "main")
    for rel, body in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "init")


class TestTriageAndFormalizer(unittest.TestCase):
    def _catalog(self) -> ModelCatalog:
        return ModelCatalog(
            network=NetworkConfig(),
            tiers={
                "fast": TierSpec("fast", "fake", "m-fast"),
                "worker": TierSpec("worker", "fake", "m-worker"),
                "rev": TierSpec("rev", "fake", "m-rev"),
            },
        )

    def test_classifier_routes_shared_board_and_flags_low_confidence(self):
        p_bill = ProjectProfile(
            id="billing",
            tracker=TrackerConfig(board_id="shared", type="memory"),
            repos={"api": RepoConfig("api", Path("/tmp/a")), "billing_web": RepoConfig("billing_web", Path("/tmp/aw"))},
            models=ModelPolicy(worker="worker", reviewer="rev", fast="fast"),
        )
        p_auth = ProjectProfile(
            id="auth",
            tracker=TrackerConfig(board_id="shared", type="memory"),
            repos={"api": RepoConfig("api", Path("/tmp/b"))},
            models=ModelPolicy(worker="worker", reviewer="rev", fast="fast"),
        )

        def make_router(conf: float, proj: str, wtype: str = "bug"):
            def factory(tier):
                return FakeProvider(
                    lambda prompt, schema: {"text": f"project: {proj}\ntype: {wtype}\nconfidence: {conf}\nreason: matched"}
                )
            return ModelRouter(self._catalog(), factory)

        task = Task(board_id="shared", key="SH-1", version=1, title="Invoice rounding", description="fix cents", status="TO DO")
        dec_ok = TaskClassifier(make_router(0.92, "billing")).classify(task, [p_bill, p_auth], run_id="r1")
        self.assertEqual(dec_ok.project_id, "billing")
        self.assertFalse(dec_ok.needs_confirmation)
        self.assertFalse(dec_ok.skip)

        dec_alias = TaskClassifier(make_router(0.90, "billing_web")).classify(task, [p_bill, p_auth], run_id="r1b")
        self.assertEqual(dec_alias.project_id, "billing")
        self.assertFalse(dec_alias.skip)

        dec_amb = TaskClassifier(make_router(0.45, "billing")).classify(task, [p_bill, p_auth], run_id="r2")
        self.assertTrue(dec_amb.needs_confirmation)

        dec_skip = TaskClassifier(make_router(0.95, "skip")).classify(task, [p_bill, p_auth], run_id="r3")
        self.assertTrue(dec_skip.skip)
        self.assertEqual(dec_skip.project_id, "")

    def test_triage_parsing_preserves_original_and_llm_channel_filter(self):
        policy = ModelPolicy(worker="worker", reviewer="rev", fast="fast")
        p_auth = ProjectProfile(
            id="auth",
            tracker=TrackerConfig(board_id="shared", type="memory"),
            repos={"api": RepoConfig("api", Path("/tmp/b"))},
            models=policy,
        )

        parsed = parse_ticket_triage(
            "TICKET_TITLE: Кнопка экспорта не работает\n"
            "TICKET_TYPE: Feature\n"
            "TICKET_LABELS: vk, js\n"
            "TICKET_PRIORITY: High\n"
            "TICKET_ACTION: defer\n"
            "TICKET_SUMMARY: Нужен новый экспорт в XLSX.\n"
            "Дополнительная заметка."
        )
        self.assertEqual(parsed["title"], "Кнопка экспорта не работает")
        self.assertEqual(parsed["type"], "Feature")
        self.assertEqual(parsed["labels"], ("vk", "js"))
        self.assertEqual(parsed["priority"], "High")
        self.assertEqual(parsed["action"], "defer")
        merged = merge_triage_description("Сырое сообщение пользователя #123", parsed["summary"])
        self.assertIn("Нужен новый экспорт в XLSX.", merged)
        self.assertIn("Сырое сообщение пользователя #123", merged)
        merged_again = merge_triage_description(merged, "Обновлённое резюме")
        self.assertIn("Обновлённое резюме", merged_again)
        self.assertEqual(merged_again.count("Сырое сообщение пользователя #123"), 1)

        def factory(tier: TierSpec):
            def handle(prompt: str, schema: dict):
                if "спасибо" in prompt:
                    return {"text": "relevant: no\nconfidence: 0.95\nreason: chatter"}
                return {"text": "relevant: yes\nconfidence: 0.88\nreason: real bug"}

            return FakeProvider(handle, model=tier.model)

        router = ModelRouter(self._catalog(), factory)
        rule = ChatChannelRule(
            id="ch1",
            chat_id="-100",
            project_id="auth",
            filter_mode="llm",
            topic_description="Auth bugs",
            confidence_threshold=0.75,
        )
        filt = ChannelMatcher([rule], router=router, profiles={"auth": p_auth})
        noise = filt.match_chat("-100", "спасибо, всё понятно, хорошего дня", run_id="r-ch1")
        self.assertFalse(noise.matched)
        real = filt.match_chat("-100", "отваливается вход через токен", run_id="r-ch2")
        self.assertTrue(real.matched)

    def test_classify_intake_distinguishes_ticket_idea_and_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root / "billing-repo", {"README.md": "# Billing Service\nHandles invoices and VAT."})
            _init_repo(root / "auth-repo", {"README.md": "# Auth Service\nOAuth login and sessions."})
            p_bill = ProjectProfile(
                id="billing",
                tracker=TrackerConfig(board_id="b-bill", type="memory", labels=("billing",)),
                repos={"api": RepoConfig("api", root / "billing-repo")},
                models=ModelPolicy(worker="worker", reviewer="rev", fast="fast"),
            )
            p_auth = ProjectProfile(
                id="auth",
                tracker=TrackerConfig(board_id="b-auth", type="memory", labels=("auth",)),
                repos={"api": RepoConfig("api", root / "auth-repo")},
                models=ModelPolicy(worker="worker", reviewer="rev", fast="fast"),
            )
            seen_prompts: list[str] = []

            def make_router(intent: str, proj: str, conf: float, wtype: str = "bug"):
                def factory(tier):
                    def handle(prompt, schema):
                        seen_prompts.append(prompt)
                        return {"text": f"intent: {intent}\nproject: {proj or 'none'}\ntype: {wtype}\nconfidence: {conf}\nreason: matched readme"}
                    return FakeProvider(handle)
                return ModelRouter(self._catalog(), factory)

            dec_ticket = TaskClassifier(make_router("ticket", "billing", 0.91)).classify_intake(
                "VAT rounding bug in invoice PDF", [p_bill, p_auth], run_id="r-t1"
            )
            self.assertFalse(dec_ticket.ambiguous)
            self.assertEqual(dec_ticket.intent, "ticket")
            self.assertEqual(dec_ticket.project_id, "billing")
            self.assertIn("Handles invoices and VAT", seen_prompts[0])

            dec_idea = TaskClassifier(make_router("idea", "", 0.88, "feature")).classify_intake(
                "Maybe someday add dark theme toggle", [p_bill, p_auth], run_id="r-t2", auto_intent=True
            )
            self.assertFalse(dec_idea.ambiguous)
            self.assertEqual(dec_idea.intent, "idea")

            dec_amb = TaskClassifier(make_router("ticket", "auth", 0.42)).classify_intake(
                "Something feels slow", [p_bill, p_auth], run_id="r-t3"
            )
            self.assertTrue(dec_amb.ambiguous)

    def test_triage_already_done_and_summary_labels(self):
        from autofixer.core.summary import format_status_reason, format_work_type_label

        p1 = parse_ticket_triage(
            "TICKET_TITLE: Флаг уже есть\n"
            "TICKET_TYPE: Bug\n"
            "TICKET_ACTION: already_done\n"
            "TICKET_SUMMARY: В коде уже реализована обработка этого флага.\n"
        )
        self.assertEqual(p1["action"], "already_done")
        self.assertEqual(p1["type"], "Bug")

        p2 = parse_ticket_triage("TICKET_ACTION: уже реализовано\nTICKET_SUMMARY: Уже есть в main.")
        self.assertEqual(p2["action"], "already_done")

        self.assertEqual(format_work_type_label("bug"), "Баг")
        self.assertEqual(format_work_type_label("feature"), "Фича")
        self.assertEqual(format_work_type_label("", "Task"), "Задача")
        self.assertEqual(format_work_type_label("unknown", ""), "")

        self.assertEqual(
            format_status_reason(simple_status="done", effective_status="done", last_run_status="already_done"),
            "Уже реализовано в коде",
        )
        self.assertEqual(
            format_status_reason(simple_status="done", effective_status="merged", last_run_status="merged"),
            "PR смерджен",
        )
        self.assertEqual(
            format_status_reason(simple_status="done", effective_status="closed_externally"),
            "Закрыто на доске",
        )
        self.assertEqual(
            format_status_reason(simple_status="deferred", effective_status="deferred", work_type="feature"),
            "Отложено: фича",
        )
        self.assertEqual(
            format_status_reason(simple_status="needs_attention", effective_status="needs_info"),
            "Недостаточно данных",
        )
        self.assertEqual(
            format_status_reason(simple_status="needs_attention", effective_status="failed"),
            "Ошибка выполнения",
        )


if __name__ == "__main__":
    unittest.main()
