"use strict";
// Temporary CI-only TLS terminator. It cannot forward to a caller-selected host.
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const [key, cert] = process.argv.slice(2);
https.createServer({ key: fs.readFileSync(key), cert: fs.readFileSync(cert) }, (req, res) => {
  if (req.headers.host !== "localhost:3443" || !req.url.startsWith("/") || req.url.startsWith("//")) {
    res.writeHead(421).end();
    return;
  }
  const upstream = http.request({
    host: "127.0.0.1", port: 3000, method: req.method, path: req.url,
    headers: { ...req.headers, host: "localhost:3443", "x-forwarded-proto": "https" },
  }, (response) => {
    res.writeHead(response.statusCode, response.headers);
    response.pipe(res);
  });
  upstream.on("error", () => {
    if (!res.headersSent) res.writeHead(502);
    res.end();
  });
  req.pipe(upstream);
}).listen(3443, "127.0.0.1");
