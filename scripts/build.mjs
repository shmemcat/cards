import { createHash } from 'node:crypto';
import { cp, mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');

function versionOf(contents) {
  return createHash('sha256').update(contents).digest('hex').slice(0, 12);
}

function replaceRequired(text, from, to, label) {
  const updated = text.replace(from, to);
  if (updated === text) throw new Error(`Missing expected asset reference ${from} in ${label}.`);
  return updated;
}

export async function buildHub({
  sourceRoot = resolve(projectRoot, 'public'),
  output = resolve(projectRoot, 'dist'),
} = {}) {
  await mkdir(output, { recursive: true });
  await cp(sourceRoot, output, {
    recursive: true,
    filter: source => !relative(sourceRoot, source).split(sep).includes('.local'),
  });

  const versions = {};
  const hashFile = async relPath => {
    versions[relPath] = versionOf(await readFile(resolve(output, relPath)));
    return versions[relPath];
  };
  const rewriteFile = async (relPath, replacements) => {
    const filePath = resolve(output, relPath);
    let text = await readFile(filePath, 'utf8');
    for (const [from, to] of replacements) {
      text = replaceRequired(text, from, to, relPath);
    }
    await writeFile(filePath, text);
    return text;
  };

  for (const leaf of ['styles.css', 'profile.css', 'theme.js', 'profile-icons.js']) {
    await hashFile(leaf);
  }

  await rewriteFile('account-client.js', [
    ["'/profile-icons.js'", `'/profile-icons.js?v=${versions['profile-icons.js']}'`],
  ]);
  await hashFile('account-client.js');

  await rewriteFile('account.js', [
    ["'/account-client.js'", `'/account-client.js?v=${versions['account-client.js']}'`],
    ["'/profile-icons.js'", `'/profile-icons.js?v=${versions['profile-icons.js']}'`],
  ]);
  await hashFile('account.js');

  await rewriteFile('app.js', [
    ["'/account-client.js'", `'/account-client.js?v=${versions['account-client.js']}'`],
  ]);
  await hashFile('app.js');

  await rewriteFile('index.html', [
    ['href="/styles.css"', `href="/styles.css?v=${versions['styles.css']}"`],
    ['src="/theme.js"', `src="/theme.js?v=${versions['theme.js']}"`],
    ['src="/app.js"', `src="/app.js?v=${versions['app.js']}"`],
  ]);

  await rewriteFile('user/index.html', [
    ['href="/styles.css"', `href="/styles.css?v=${versions['styles.css']}"`],
    ['href="/profile.css"', `href="/profile.css?v=${versions['profile.css']}"`],
    ['src="/theme.js"', `src="/theme.js?v=${versions['theme.js']}"`],
    ['src="/app.js"', `src="/app.js?v=${versions['app.js']}"`],
    ['src="/account.js"', `src="/account.js?v=${versions['account.js']}"`],
  ]);

  return versions;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await buildHub();
  console.log('Built Cards landing page in dist/');
}
