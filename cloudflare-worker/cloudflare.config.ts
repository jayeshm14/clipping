export default {
  name: "clipping-pipeline",
  main: "./worker.js",
  compatibilityDate: "2026-12-06",
  compatibilityFlags: ["nodejs_compat"],
  observability: {
    enabled: true,
    logs: { enabled: true, invocationLogs: true },
    traces: { enabled: true },
  },
  bindings: {
    r2Buckets: [
      {
        binding: "CLIPS_BUCKET",
        bucketName: "clipping-pipeline-clips",
      },
    ],
  },
  vars: {
    POSTIZ_BASE_URL: "https://api.postiz.com/public/v1",
    POSTIZ_AUTH_URL: "https://platform.postiz.com/oauth/authorize",
    POSTIZ_TOKEN_URL: "https://api.postiz.com/oauth/token",
    POSTIZ_SCHEDULE_GAP_HOURS: "6",
    GITHUB_REPO: "jayeshm14/clipping",
    GITHUB_WORKFLOW: "clip-to-cloudflare.yml",
    GITHUB_REF: "main",
  },
};
