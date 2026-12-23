import React from 'react';
import {AbsoluteFill, Composition, Easing, Img, Sequence, interpolate, spring, staticFile, useCurrentFrame} from 'remotion';
import '@fontsource/anton';
import '@fontsource-variable/inter';
import '@fontsource-variable/jetbrains-mono';

const FPS = 30;
const RED = '#ff3030';
const INK = '#f7f3ee';
const NIGHT = '#0b0707';
const TITLE = 'Anton';
const TEXT = '"Inter Variable"';
const MONO = '"JetBrains Mono Variable"';

const toFrame = (s) => Math.round(s * FPS);
const pad = (n) => String(Math.max(0, Math.floor(n))).padStart(4, '0');
const ramp = (x, from, to, easing = Easing.out(Easing.cubic)) =>
  interpolate(x, from, to, {extrapolateLeft: 'clamp', extrapolateRight: 'clamp', easing});
const pop = (frame, delay = 0, config = {damping: 15, stiffness: 170}) => spring({frame: frame - delay, fps: FPS, config});
// Anton capitals are about 0.45em wide, so long titles shrink instead of running off screen
const fit = (text, max) => Math.min(max, 980 / (0.45 * Math.max(1, text.length)));

const splitInTwo = (text) => {
  if (text.length <= 13) return [text];
  const words = text.split(' ');
  let best = [text];
  for (let i = 1; i < words.length; i++) {
    const pair = [words.slice(0, i).join(' '), words.slice(i).join(' ')];
    if (Math.max(...pair.map((x) => x.length)) < Math.max(...best.map((x) => x.length))) best = pair;
  }
  return best;
};

const centred = {position: 'absolute', left: 0, width: 1080, textAlign: 'center'};
const titleStyle = {...centred, fontFamily: TITLE, textTransform: 'uppercase', lineHeight: 1.06, color: INK,
  textShadow: '0 10px 50px rgba(0,0,0,.8)'};

const Presenter = ({frames, from = 1.05, to = 1.14, y = 0, dark = 0.35, tint = 0, offset = 0, length = 70}) => {
  const frame = useCurrentFrame();
  const zoom = interpolate(frame, [0, length], [from, to]) + 0.1 * (1 - pop(frame, 0, {damping: 20, stiffness: 120}));
  return (
    <AbsoluteFill>
      <Img src={staticFile(`presenter/${pad((frame * 0.8 + offset) % frames)}.jpg`)}
        style={{width: 1080, height: 1920, transform: `translateY(${y}px) scale(${zoom})`, transformOrigin: '50% 36%'}} />
      <AbsoluteFill style={{background: `linear-gradient(180deg, rgba(5,3,3,${dark + 0.4}) 0%, rgba(5,3,3,${dark * 0.2}) 38%, rgba(5,3,3,${dark}) 62%, rgba(5,3,3,.94) 100%)`}} />
      {tint ? <AbsoluteFill style={{background: RED, mixBlendMode: 'multiply', opacity: tint}} /> : null}
    </AbsoluteFill>
  );
};

const Stage = ({children}) => {
  const frame = useCurrentFrame();
  return (
    <AbsoluteFill style={{background: NIGHT}}>
      <AbsoluteFill style={{background: `radial-gradient(900px 700px at ${70 + 8 * Math.sin(frame / 40)}% 12%, rgba(255,48,48,.34), transparent 70%), radial-gradient(800px 800px at 10% 85%, rgba(140,20,20,.38), transparent 70%)`}} />
      {children}
    </AbsoluteFill>
  );
};

const Tag = ({children, y, delay = 0, background = RED, color = '#fff'}) => {
  const p = pop(useCurrentFrame(), delay);
  return (
    <div style={{...centred, top: y, display: 'flex', justifyContent: 'center'}}>
      <div style={{transform: `scale(${p})`, background, color, font: `800 44px ${TEXT}`, padding: '20px 38px', borderRadius: 22,
        boxShadow: '0 20px 60px rgba(0,0,0,.5)', display: 'flex', gap: 18, alignItems: 'center'}}>{children}</div>
    </div>
  );
};

const Hook = ({scene, frames, length}) => {
  const frame = useCurrentFrame();
  const underline = ramp(frame, [10, 19], [0, 1]);
  const lines = splitInTwo(scene.bottom);
  return (
    <>
      <Presenter frames={frames} from={1} to={1.12} dark={0.45} length={length} />
      <div style={{...titleStyle, top: 226, fontSize: fit(`${scene.top} ${scene.accent}`, 196), transform: `scale(${1.05 - 0.05 * pop(frame)})`}}>
        {scene.top}{' '}
        <span style={{position: 'relative', display: 'inline-block', color: RED}}>
          {scene.accent}
          <i style={{position: 'absolute', left: 0, bottom: -16, height: 16, width: `${underline * 100}%`, background: INK, borderRadius: 8, transform: 'rotate(-1.5deg)'}} />
        </span>
      </div>
      <div style={{...titleStyle, top: 1150, fontSize: Math.min(...lines.map((l) => fit(l, 150))), transform: `translateY(${(1 - pop(frame, 2)) * 30}px)`}}>
        {lines.map((l) => <div key={l}>{l}</div>)}
      </div>
    </>
  );
};

// The recording in an app window, with a slow camera move
const Footage = ({scene, length, index}) => {
  const frame = useCurrentFrame();
  const {shot} = scene;
  const width = 968;
  const height = Math.min(1110, width * shot.ratio);
  const top = 232 + (1110 - height) / 2;
  const enter = pop(frame, 0, {damping: 18, stiffness: 145});
  const current = ramp(frame, [0, length], [shot.first, shot.last], Easing.linear);
  const drift = interpolate(frame, [0, length], index % 2 ? [1.1, 1.02] : [1.02, 1.1]);
  const tilt = (index % 2 ? 3 : -3) * (1 - ramp(frame, [0, length], [0, 0.7], Easing.linear));
  return (
    <Stage>
      <div style={{position: 'absolute', left: 56, top, width, perspective: 1800}}>
        <div style={{transform: `translateY(${(1 - enter) * 320}px) rotateX(${(1 - enter) * 20}deg) rotateY(${tilt}deg) scale(${0.9 + 0.1 * enter})`,
          opacity: Math.min(1, enter * 2), borderRadius: 34, overflow: 'hidden', background: '#17110f',
          boxShadow: '0 50px 120px rgba(0,0,0,.75), 0 0 0 2px rgba(255,255,255,.14)'}}>
          <div style={{height: 58, display: 'flex', alignItems: 'center', gap: 12, padding: '0 24px'}}>
            {['#ff5f57', '#febc2e', '#28c840'].map((c) => <i key={c} style={{width: 16, height: 16, flexShrink: 0, borderRadius: 9, background: c}} />)}
            <span style={{marginLeft: 14, color: '#a99f98', font: `500 25px ${MONO}`, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis'}}>{shot.title}</span>
          </div>
          <div style={{height, overflow: 'hidden', background: '#fff'}}>
            <Img src={staticFile(`${shot.id}/${pad(current)}.jpg`)} style={{width, display: 'block', transform: `scale(${drift})`, transformOrigin: '50% 30%'}} />
          </div>
        </div>
      </div>
      {scene.label ? <Tag y={Math.min(1220, top + height + 10)} delay={10}>{scene.label}</Tag> : null}
    </Stage>
  );
};

const Turn = ({scene, frames, length}) => {
  const frame = useCurrentFrame();
  const worse = toFrame(scene.words[scene.words.length - 1].s - scene.from);
  const p = pop(frame, worse);
  return (
    <>
      <Presenter frames={frames} from={1.34} to={1.5} y={70} dark={0.4} tint={0.45} offset={90} length={length} />
      <div style={{...titleStyle, top: 250, fontSize: 150}}>It gets</div>
      <div style={{...titleStyle, top: 400, fontSize: 270, color: RED, opacity: Math.min(1, p * 3), transform: `scale(${1.35 - 0.35 * p})`}}>worse</div>
    </>
  );
};

const Stars = ({scene, length}) => {
  const frame = useCurrentFrame();
  const done = Math.min(50, Math.max(12, length - 14));
  const value = ramp(frame, [3, done], [0, scene.value]);
  const shown = scene.value < 10 ? value.toFixed(1).replace(/\.0$/, '') : Math.round(value);
  return (
    <Stage>
      <div style={{...centred, top: 430}}>
        <svg width="250" height="250" viewBox="0 0 24 24" style={{transform: `rotate(${(1 - pop(frame)) * -140}deg) scale(${pop(frame) + 0.12 * pop(frame, done, {damping: 9, stiffness: 200})})`}}>
          <path d="M12 1.5l3.2 6.7 7.3 1-5.3 5.1 1.3 7.3L12 18l-6.5 3.6 1.3-7.3L1.5 9.2l7.3-1z" fill="#ffc83d" />
        </svg>
      </div>
      <div style={{...titleStyle, top: 690, fontSize: 400}}>{shown}K</div>
      <div style={{...centred, top: 1130, font: `700 54px ${TEXT}`, color: '#cfc6bf'}}>stars on GitHub</div>
    </Stage>
  );
};

const Stamp = ({scene}) => {
  const p = pop(useCurrentFrame());
  return (
    <AbsoluteFill style={{background: RED}}>
      <div style={{...titleStyle, top: 600, fontSize: 330, color: '#fff', textShadow: 'none', transform: `scale(${1.3 - 0.3 * p})`}}>
        {scene.lines.map((l) => <div key={l}>{l}</div>)}
      </div>
    </AbsoluteFill>
  );
};

// All closing lines share one shot, so it is rendered once and the buttons change over it
const End = ({scenes, name, frames, length}) => {
  const frame = useCurrentFrame();
  const start = scenes[0].from;
  const p = pop(frame, 2);
  const active = [...scenes].reverse().find((s) => frame >= toFrame(s.from - start));
  return (
    <>
      <Presenter frames={frames} from={1.02} to={1.12} dark={0.55} offset={40} length={length} />
      <div style={{...titleStyle, top: 240, fontSize: fit(name, 190), opacity: Math.min(1, p * 3), transform: `scale(${1.35 - 0.35 * p})`}}>{name}</div>
      {scenes.filter((s) => s.cta && s === active).map((s) => (
        <Sequence key={s.cta} from={toFrame(s.from - start)}>
          {s.cta === 'save' ? (
            <Tag y={1130} background={INK} color="#120a0a">
              <svg width="44" height="54" viewBox="0 0 20 25"><path d="M2 1h16v22l-8-6-8 6z" fill={RED} /></svg>
              Save this for later
            </Tag>
          ) : <Tag y={1130}>Follow @tech_nuggetz</Tag>}
        </Sequence>
      ))}
    </>
  );
};

const captionChunks = (scenes) => scenes
  .filter((s) => ['footage', 'presenter', 'end'].includes(s.kind))
  .flatMap(({words}) => {
    const chunks = [];
    let chunk = [];
    words.forEach((word, i) => {
      chunk.push(word);
      const next = words[i + 1];
      const length = chunk.map((w) => w.t).join(' ').length;
      if (!next || /[.,?!]$/.test(word.t) || chunk.length >= 4 || length + next.t.length > 20) {
        chunks.push(chunk);
        chunk = [];
      }
    });
    return chunks;
  });

const Captions = ({scenes}) => {
  const time = useCurrentFrame() / FPS;
  const chunks = captionChunks(scenes);
  const i = chunks.findIndex((c, n) => {
    const next = chunks[n + 1] ? chunks[n + 1][0].s - 0.04 : Infinity;
    return time >= c[0].s - 0.04 && time < Math.min(c[c.length - 1].e + 0.2, next);
  });
  if (i < 0) return null;
  const chunk = chunks[i];
  const p = pop(Math.round((time - chunk[0].s + 0.04) * FPS), 0, {damping: 14, stiffness: 260});
  const size = Math.min(78, 1650 / chunk.map((w) => w.t).join(' ').length);
  return (
    <div style={{position: 'absolute', top: 1424, left: 60, width: 960, textAlign: 'center', font: `850 ${size}px ${TEXT}`, letterSpacing: -2,
      color: '#fff', transform: `scale(${0.86 + 0.14 * p})`, textShadow: '0 4px 24px rgba(0,0,0,.9), 0 2px 4px #000'}}>
      {chunk.map((w, n) => {
        const until = chunk[n + 1] ? chunk[n + 1].s - 0.03 : Infinity;
        return <span key={w.s} style={{color: time >= w.s - 0.03 && time < until ? '#ff4a4a' : '#fff'}}>{w.t}{n < chunk.length - 1 ? ' ' : ''}</span>;
      })}
    </div>
  );
};

const VIEWS = {hook: Hook, footage: Footage, turn: Turn, stars: Stars, stamp: Stamp};

const Reel = ({scenes, total, name, presenterFrames}) => {
  const frame = useCurrentFrame();
  const body = scenes.filter((s) => s.kind !== 'end');
  const ending = scenes.filter((s) => s.kind === 'end');
  const endStart = toFrame(ending[0].from);
  const cuts = [...body.slice(1), ending[0]].map((s) => frame - toFrame(s.from));
  const flash = cuts.find((d) => d >= 0 && d < 3);
  return (
    <AbsoluteFill style={{background: NIGHT}}>
      {body.map((scene, index) => {
        const from = toFrame(scene.from);
        const length = toFrame(scene.to) - from;
        const View = VIEWS[scene.kind];
        return (
          <Sequence key={scene.from} from={from} durationInFrames={length}>
            {View ? <View scene={scene} frames={presenterFrames} length={length} index={index} />
              : <Presenter frames={presenterFrames} from={1.3} to={1.42} y={60} offset={150} length={length} />}
          </Sequence>
        );
      })}
      <Sequence from={endStart}>
        <End scenes={ending} name={name} frames={presenterFrames} length={toFrame(total) - endStart} />
      </Sequence>
      <Captions scenes={scenes} />
      {flash === undefined ? null : <AbsoluteFill style={{background: '#fff', opacity: [0.22, 0.1, 0.04][flash]}} />}
      <div style={{...centred, top: 166, font: `700 28px ${TEXT}`, color: 'rgba(255,255,255,.62)'}}>@tech_nuggetz</div>
    </AbsoluteFill>
  );
};

export const Root = () => (
  <Composition id="Reel" component={Reel} width={1080} height={1920} fps={FPS} durationInFrames={FPS}
    defaultProps={{scenes: [], total: 1, name: '', presenterFrames: 1}}
    calculateMetadata={({props}) => ({durationInFrames: toFrame(props.total)})} />
);
