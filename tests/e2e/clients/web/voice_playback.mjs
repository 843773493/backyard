import { spawnSync } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';

// 每个候选词、同音干扰词和普通会话词等权。识别器不知道本次种子或正确答案。
const vocabulary = `a again an and appears apple apples are black blue book box brown chair chapel click clicked
coin cold dark desk done door file finished five flower four garden gardens girl gold golden good gray green grey
has hello here home hot house i in is it laptop lemon light like little loading message mountain mouse new nine no
not notebook now number numbers on once one orange oranges page pear pencil pink please purple read ready receipt
red result right river riverbank rivers rose roses say says screen see seven silver silverware six sky sorry speaker
submit submitted sun table task test text the this three to tool tree trees try two us variety very violet water
white wind window windows winter word words world would wrong yellow yellowish yes you your zero`.split(/\s+/);

async function desktopLanguageModel(artifacts) {
  const words = ['<s>', '</s>', ...vocabulary];
  const probability = (-Math.log10(words.length)).toFixed(4);
  const path = join(artifacts, 'desktop-words.arpa');
  await writeFile(path, ['\\data\\', `ngram 1=${words.length}`, '', '\\1-grams:',
    ...words.map(word => `${probability}\t${word}`), '', '\\end\\', ''].join('\n'));
  return path;
}

export function desktopMarker(output) {
  const found = new Set();
  for (const [, segment] of output.matchAll(/^lavfi\.asr\.text=(.*)$/gm)) {
    for (const match of segment.matchAll(/\b(?:orange|yellow|purple|silver) (?:apple|garden|river|window)\b/gi)) {
      found.add(match[0].toLowerCase());
    }
  }
  return found.size === 1 ? [...found][0] : null;
}

export async function checkPlayback(data, artifacts, desktop, answer) {
  const model = '/usr/share/pocketsphinx/model/en-us';
  const lm = desktop ? await desktopLanguageModel(artifacts) : model + '/en-us.lm.bin';
  const check = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', '-i', 'pipe:0', '-af',
    'aresample=16000,apad=pad_dur=1,asr=hmm=' + model + '/en-us:dict=' + model + '/cmudict-en-us.dict:lm='
    + lm + ',ametadata=print:key=lavfi.asr.text:file=-', '-f', 'null', '-'],
    { input: data, encoding: 'utf8', timeout: 15000 });
  if (check.status !== 0) throw new Error(`播放轨道识别失败，FFmpeg ${check.error?.code ?? check.status}`);
  return desktop ? desktopMarker(check.stdout) === answer : check.stdout.toLowerCase().includes(answer);
}
