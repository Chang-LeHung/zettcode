"""Start a task group through an ordinary agent turn, without a swarm service."""

from zettcode.plugin_api import PlainCommandContext, Plugin, PluginContext, TextCommandResult, TurnCommandResult

from .bgagent import BackgroundAgent


class Swarm(Plugin[PluginContext]):
    """Register the prompt preset that coordinates a team of native daemons."""

    name = "swarm"
    description = "Lead a team of background daemons in a new group, assign work privately, and summarize the results"

    def activate(self, ctx: PluginContext) -> None:
        """Offer the same preset in terminal and headless clients."""
        ctx.commands.register(
            "/swarm",
            "Create a fresh task group and start up to four ZettCode daemons in this workspace. "
            "The current agent leads: it assigns work privately, returns after dispatch, "
            "and summarizes results in the group as workers report back. "
            "Requires full shell access for the lead; workers run at safe. Usage: `/swarm <task>`.",
            self.start,
            when_busy="queue",
        )

    def start(self, context: PlainCommandContext) -> TextCommandResult | TurnCommandResult:
        """Return instructions only. The current agent uses the existing shell and broker tools."""
        task = context.argument.strip()
        if not task:
            raise ValueError("Usage: /swarm <task>")
        if context.level != "full":
            return TextCommandResult(
                notification="/swarm needs full shell access to launch daemons. "
                "In a trusted workspace, run /permission full first. No task was sent."
            )
        command = BackgroundAgent.command()
        prompt = (
            "Coordinate a team of native ZettCode daemons to complete the task below. You are the lead. "
            "Start the team now; do not merely propose a plan, look for a standing Swarm bot, or do the task yourself.\n\n"
            '1. Use manage_group(action="create", group=NAME) to open a fresh group with a unique short name '
            "such as swarm-review-k4p2. You are a member of the group you create. On a name collision, choose a new "
            "name; never reuse an existing group. If you cannot create the group, stop before spawning anything.\n\n"
            "2. Divide the task into at most four assignments; start one daemon per assignment. "
            "Name each worker for its assignment and start it in this session's workspace, with shell arguments quoted:\n\n"
            f"    {command} spawn --name WORKER_NAME --permission safe --parent-session-id self --json\n\n"
            "Take each returned session ID and use "
            'manage_group(action="add", group=NAME, members=WORKER_ID) to add that worker. Never grant workers full '
            "shell access. For research and review, tell workers not to edit files. If work requires editing, "
            "designate at most one writer and avoid conflicting or concurrent edits in the shared working tree.\n\n"
            "3. Post the goal and planned assignments in the group. Then assign work by private message to each "
            'worker by exact ID using send_message(to=WORKER_ID, mode="followup", message=...). Include the group '
            "name as task ID, a distinct assignment ID, relevant context, scope and acceptance checks. Tell workers "
            "to ignore group chatter, not spawn more agents, and send one private report to the lead's exact session "
            "ID you include in the assignment. Your own exact ID is in `ZETTCODE_SESSION_ID` in your shell; put it "
            "in the assignment. The report should carry both IDs, the result or blocker, and evidence. Do not "
            "dispatch to a worker that failed to join. "
            "Report startup, membership or delivery failures and list any started but unassigned daemons.\n\n"
            "4. Tell the user the group name, assignments, worker IDs and actual dispatch outcome, then return "
            "without polling. Delivery is not completion. On later turns, match private reports to the assigned "
            "worker's exact sender ID, task ID and assignment ID. Count each report once. When all dispatched "
            "assignments have reported, summarize the results, blockers and unverified work once in the group and "
            "in this conversation. If the user asks to close it early, mark missing work incomplete. "
            "Don't reply to worker acknowledgments or interpret group chatter as a new task. Preserve the group "
            "and session history. Don't commit, push, deploy or take destructive action unless the user requested it.\n\n"
            f"User task (preserve its requirements):\n{task}"
        )
        return TurnCommandResult(prompt=prompt, shown=f"/swarm {task}")
