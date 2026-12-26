# Building a Multi-Agent "Tower" as a Student: What I Learned Coordinating AI Coding Agents

I'm a microelectronics undergraduate at East China Normal University. Over the past few months I've been experimenting with running several AI coding agents side by side — different models, different tools — and I kept hitting the same problem: the agents were individually capable, but coordinating them was chaos. Tasks got duplicated, results conflicted, and nobody remembered what had already been decided.

So I built a small coordination layer I call the "tower" (as in an air-traffic control tower). It's deliberately boring technology: a shared task board with five states (queued, claimed, in progress, review, done), a decision log, and a simple message queue that any agent can read and write. No agent is in charge; the board is the source of truth, and a human (me) approves anything irreversible.

## Three lessons that actually mattered

**1. State beats chat.** Agents chatting freely sounds appealing, but free-form conversation doesn't converge. A task board with explicit states forced every piece of work to have an owner, a status, and a verifiable result. If it isn't on the board, it doesn't exist.

**2. Verification is a separate job.** The agent that produces code or numbers should never be the only one checking them. I split work so that one agent builds and another reviews against the original requirements — the same discipline you'd use in any engineering team.

**3. Keep credentials out of the shared space.** The tower stores tasks and results, never API keys. Each agent authenticates through its own tool. That one rule prevented a whole category of accidents.

## Where Microsoft Learn and Azure fit in

Studying this properly meant filling gaps in cloud and AI fundamentals. A few resources I genuinely used and recommend to other students:

- The [Azure AI Fundamentals learning path](https://learn.microsoft.com/en-us/training/paths/get-started-with-artificial-intelligence-on-azure/?wt.mc_id=studentamb_707579) on Microsoft Learn — a solid, structured intro to AI workloads on Azure.
- [Microsoft Azure AI Foundry documentation](https://learn.microsoft.com/en-us/azure/ai-foundry/?wt.mc_id=studentamb_707579) — how to deploy and evaluate models, including third-party models, through one platform.
- The [Student Hub on Microsoft Learn](https://learn.microsoft.com/en-us/training/student-hub/?wt.mc_id=studentamb_707579) — student-specific resources, including Azure for Students credits that let you run a small always-on VM for projects like this tower without a credit card.
- [Build AI apps with Azure OpenAI](https://learn.microsoft.com/en-us/training/paths/develop-ai-solutions-azure-openai/?wt.mc_id=studentamb_707579) — practical modules on prompts, embeddings, and responsible AI.

## What's next

The tower currently runs locally. My plan for the winter break is to move it onto a small Azure VM so the board stays up while I travel, and to add adapters so agents can claim tasks automatically instead of me dispatching by hand.

If you're a student experimenting with AI agents, my advice is simple: don't start with more agents. Start with a board, clear states, and a review step. Coordination is the hard part — and it's also the part that teaches you the most.

*I'm a registered member of the Microsoft Student Ambassadors program, sharing resources I found useful while learning.*
