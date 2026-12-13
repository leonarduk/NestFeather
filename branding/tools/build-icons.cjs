// Generates NestFeather icon assets from inline SVG. Usage: node build.cjs <outdir>
const {chromium}=require('playwright');const fs=require('fs');const path=require('path');
const out=process.argv[2];fs.mkdirSync(out,{recursive:true});
const BG='#3b2a6b',CREAM='#f4f1ea',AMBER='#ffb347';
const mark=(detail)=>`
<rect x="116" y="124" width="48" height="264" rx="24" fill="${CREAM}"/><rect x="348" y="124" width="48" height="264" rx="24" fill="${CREAM}"/>
<g transform="translate(256 256) rotate(-40)">
<path d="M0-205C86-135 96 20 0 190C-62 60-72-115 0-205Z" fill="${AMBER}" stroke="${BG}" stroke-width="16" stroke-linejoin="round"/>
<path d="M0-175V245" stroke="${BG}" stroke-width="${detail?10:16}" stroke-linecap="round"/>
<path d="M0 190V245" stroke="${AMBER}" stroke-width="${detail?10:16}" stroke-linecap="round"/>
${detail?`<g stroke="${BG}" stroke-width="8" stroke-linecap="round"><path d="M0-110L40-140M0-60L56-100M0-10L62-52M0 40L52 0M0-100L-36-125M0-50L-48-82M0 0L-52-34M0 50L-40 24"/></g>`:''}
</g>`;
// scale/centre the mark inside w x h canvas; frac = mark height as fraction of h
const svg=(w,h,{frac=0.8,rx=0,detail=true,bg=true,maskable=false}={})=>{
 const s=(Math.min(w,h)*frac)/400; // mark spans roughly 400 units
 return `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">${bg?`<rect width="${w}" height="${h}" rx="${rx}" fill="${BG}"/>`:''}<g transform="translate(${w/2} ${h/2}) scale(${s}) translate(-256 -256)">${mark(detail)}</g></svg>`;};
const jobs=[];const add=(f,w,h,o={})=>jobs.push({f,w,h,s:svg(w,h,o)});
// square tiles (full-bleed; Windows applies its own plating)
const sq=(name,base,scales,o)=>scales.forEach(([sc,suf])=>{const n=Math.round(base*sc);add(`${name}.scale-${sc*100}.png`,n,n,o)});
sq('Square44x44Logo',44,[1,1.25,1.5,2,4].map(x=>[x]),{frac:.9,detail:false});
[16,24,32,48,256].forEach(n=>{add(`Square44x44Logo.targetsize-${n}.png`,n,n,{frac:.92,detail:n>=48});
 add(`Square44x44Logo.targetsize-${n}_altform-unplated.png`,n,n,{frac:.92,detail:n>=48,bg:false})});
sq('StoreLogo',50,[1,1.25,1.5,2,4].map(x=>[x]),{frac:.9,detail:false});
sq('Square71x71Logo',71,[1,1.25,1.5,2,4].map(x=>[x]),{frac:.78,detail:false});
sq('Square150x150Logo',150,[1,1.25,1.5,2,4].map(x=>[x]),{frac:.74,detail:true});
sq('Square310x310Logo',310,[1,1.25,1.5,2,4].map(x=>[x]),{frac:.7,detail:true});
[[1,310,150],[1.25,388,188],[1.5,465,225],[2,620,300],[4,1240,600]].forEach(([sc,w,h])=>add(`Wide310x150Logo.scale-${sc*100}.png`,w,h,{frac:.72,detail:true}));
[[1,620,300],[1.25,775,375],[1.5,930,450],[2,1240,600]].forEach(([sc,w,h])=>add(`SplashScreen.scale-${sc*100}.png`,w,h,{frac:.5,detail:true}));
// web
add('favicon-16.png',16,16,{rx:3,frac:.95,detail:false});add('favicon-32.png',32,32,{rx:6,frac:.95,detail:false});
add('apple-touch-icon.png',180,180,{frac:.8});
add('icon-192.png',192,192,{rx:36,frac:.8});add('icon-512.png',512,512,{rx:96,frac:.8});
add('icon-maskable-512.png',512,512,{frac:.62});
[16,24,32,48,64,128,256].forEach(n=>add(`ico/${n}.png`,n,n,{rx:Math.round(n*.19),frac:.9,detail:n>=48}));
add('master-1024.png',1024,1024,{rx:192,frac:.8});
(async()=>{const b=await chromium.launch();const p=await b.newPage();
 for(const j of jobs){await p.setViewportSize({width:j.w,height:j.h});
  await p.setContent(`<body style="margin:0;background:transparent">${j.s}</body>`);
  const fp=path.join(out,j.f);fs.mkdirSync(path.dirname(fp),{recursive:true});
  await p.screenshot({path:fp,omitBackground:true,clip:{x:0,y:0,width:j.w,height:j.h}});}
 await b.close();
 fs.writeFileSync(path.join(out,'icon.svg'),svg(512,512,{rx:96,frac:.8}));
 fs.writeFileSync(path.join(out,'icon-simple.svg'),svg(512,512,{rx:96,frac:.8,detail:false}));
 console.log(jobs.length,'files');})();
