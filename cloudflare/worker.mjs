const dispatchUrl = "https://api.github.com/repos/oskarklenke-a11y/catalyst-fast-radar/actions/workflows/radar.yml/dispatches";

export default {
  async scheduled(controller, env) {
    if (!env.GITHUB_ACTIONS_TOKEN) {
      throw new Error("Missing GitHub Actions credential");
    }

    const probe = env.RADAR_MODE !== "live";
    let response;
    try {
      response = await fetch(dispatchUrl, {
        method: "POST",
        redirect: "manual",
        signal: AbortSignal.timeout(20_000),
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${env.GITHUB_ACTIONS_TOKEN}`,
          "Content-Type": "application/json",
          "User-Agent": "catalyst-fast-radar-scheduler/1.0",
          "X-GitHub-Api-Version": "2026-03-10",
        },
        body: JSON.stringify({ ref: "main", inputs: { probe, test_discord: false, test_handoff: false } }),
      });
    } catch {
      throw new Error("GitHub workflow dispatch could not be confirmed");
    }

    if (response.status !== 200 && response.status !== 204) {
      throw new Error(`GitHub workflow dispatch failed with HTTP ${response.status}`);
    }

    const result = response.status === 200 ? await response.json() : {};
    console.log(JSON.stringify({
      event: "radar_dispatch_accepted",
      scheduled_at: new Date(controller.scheduledTime).toISOString(),
      probe,
      github_run_id: result.workflow_run_id ?? null,
    }));
  },

  fetch() {
    return new Response("Not found", { status: 404 });
  },
};
