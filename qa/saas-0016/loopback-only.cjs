"use strict";

// QA only. Enable Chromium loopback transport even if an unchanged smoke test
// adds a page-local route before the context route can see a request.
const { chromium } = require("playwright");
const launch = chromium.launch.bind(chromium);
const accepted = new Set(["localhost", "127.0.0.1", "[::1]"]);
function local(url) {
  const value = new URL(url);
  return ["http:", "https:"].includes(value.protocol) && accepted.has(value.hostname);
}
chromium.launch = async (options = {}) => {
  if (options.proxy || (options.args ?? []).length || options.ignoreDefaultArgs) {
    throw new Error("Unexpected extra browser transport configuration");
  }
  const browser = await launch({
    ...options,
    args: ["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost"],
    proxy: { server: "http://127.0.0.1:9", bypass: "localhost,127.0.0.1,[::1]" },
  });
  const newContext = browser.newContext.bind(browser);
  browser.newContext = async (contextOptions = {}) => {
    if (contextOptions.proxy || contextOptions.permissions?.length) {
      throw new Error("Unexpected transport or device permission in browser fixture");
    }
    const ctx = await newContext({ ...contextOptions, serviceWorkers: "block", permissions: [] });
    await ctx.route("**/*", async (route) => {
      if (local(route.request().url())) await route.fallback();
      else {
        console.error("Unexpected non-loopback browser request blocked");
        process.exitCode = 1;
        await route.abort("blockedbyclient");
        // Some legacy runners invoke exit explicitly even on success.
        process.exit(1);
      }
    });
    return ctx;
  };
  return browser;
};
