import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  getPyprojectVersion,
  pythonPackages,
} from "./python-package-versions.mjs";

const rootDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const isDryRun = process.argv.includes("--dry-run");
const useBuiltDistributions = process.argv.includes("--from-dist");
const hasPypiToken = Boolean(process.env.PYPI_TOKEN);

if (hasPypiToken) {
  process.env.UV_PUBLISH_TOKEN ??= process.env.PYPI_TOKEN;
}

const authArgs = isDryRun
  ? ["--dry-run", "--trusted-publishing", "never"]
  : hasPypiToken
    ? []
    : ["--trusted-publishing", "always"];

for (const pythonPackage of pythonPackages) {
  const packageDir = path.join(rootDir, pythonPackage.packageDir);
  const pyprojectPath = path.join(rootDir, pythonPackage.pyprojectPath);
  const pyproject = fs.readFileSync(pyprojectPath, "utf8");
  const version = getPyprojectVersion(pyproject, pyprojectPath);

  if (await isVersionPublished(pythonPackage.pypiName, version)) {
    console.log(`${pythonPackage.pypiName}@${version} already exists on PyPI; skipping`);
    continue;
  }

  if (!useBuiltDistributions) {
    fs.rmSync(path.join(packageDir, "dist"), { force: true, recursive: true });
    run("uv", ["run", "python", "-m", "build"], packageDir);
  }

  const distFiles = fs
    .readdirSync(path.join(packageDir, "dist"))
    .map((fileName) => path.join("dist", fileName));

  if (distFiles.length === 0) {
    throw new Error(`No distributions found in ${path.join(packageDir, "dist")}`);
  }

  run("uv", ["publish", ...authArgs, ...distFiles], packageDir);
}

async function isVersionPublished(packageName, version) {
  const response = await fetch(`https://pypi.org/pypi/${packageName}/${version}/json`);

  if (response.status === 404) {
    return false;
  }

  if (!response.ok) {
    throw new Error(`Could not check PyPI for ${packageName}@${version}: ${response.status}`);
  }

  return true;
}

function run(command, args, cwd) {
  const result = spawnSync(command, args, {
    cwd,
    stdio: "inherit",
    shell: process.platform === "win32",
  });

  if (result.status !== 0) {
    throw new Error(`${command} ${args.join(" ")} failed with exit code ${result.status}`);
  }
}
