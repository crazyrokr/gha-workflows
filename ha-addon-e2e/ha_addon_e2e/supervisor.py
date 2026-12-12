"""The fake Supervisor the harness serves add-on options from."""

FAKE_SUPERVISOR_JS = """
const http = require("http"), fs = require("fs");
const ok = (res, data) => {
    res.writeHead(200, {"content-type": "application/json"});
    res.end(JSON.stringify({result: "ok", data: data}));
};
http.createServer((req, res) => {
    const path = req.url.split("?")[0];
    if (path === "/addons/self/options/config") {
        let data = {};
        try { data = JSON.parse(fs.readFileSync("/data/options.json", "utf8")); } catch (e) {}
        ok(res, data);
    } else if (path === "/supervisor/ping") {
        ok(res, "pong");
    } else if (path === "/addons/self/info" || path === "/info"
               || path === "/supervisor/info" || path === "/core/info") {
        ok(res, {});
    } else {
        res.writeHead(404, {"content-type": "application/json"});
        res.end(JSON.stringify({result: "error", message: "not found"}));
    }
}).listen(80);
"""
