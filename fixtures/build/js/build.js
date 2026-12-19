const fs = require("node:fs");
fs.mkdirSync("lib", { recursive: true });
fs.writeFileSync("lib/index.js", `module.exports = ${JSON.stringify(require("./package.json").version)};\n`);
