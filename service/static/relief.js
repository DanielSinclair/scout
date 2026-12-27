// The HTML, poster and road list remain usable independently of WebGL and the tile hosts.
(() => {
  const $ = id => document.getElementById(id);
  const hero = $('hero'), terrain = $('terrain'), card = $('pass'), tip = $('tooltip');
  const car = document.documentElement.classList.contains('car');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const slow = () => reduced.matches || navigator.connection?.saveData ||
    /2g|3g/.test(navigator.connection?.effectiveType || '');
  const bounds = [-121.2,38.4,-119.6,39.9];
  const path = [[-120.43,39.175,-7,44],[-120.27,39.24,7,49],
                [-120.095,39.085,13,46],[-120.19,38.945,0,49]];
  const codes = {'R-1':'chain-r1','R-2':'chain-r2','R-3':'chain-r3',CLOSED:'closed',HT:'warn',clear:'clear'};
  const names = {'R-1':'R-1 chains','R-2':'R-2 chains','R-3':'R-3 chains',CLOSED:'Closed',HT:'Traffic held',
                 clear:'',unknown:''};
  const colors = getComputedStyle(document.documentElement);
  const color = s => codes[s] ? colors.getPropertyValue('--'+codes[s]).trim() : '#b0bcc2';
  const now = () => Date.now()/1000;
  let map, data, shown, lead, nextExpiry = Infinity, ready = false, visible = false, started = false;
  let paused = false, automatic = false, idle = 0, elapsed = 0, last = 0, raf, lastFetch = 0;
  let pins = [], labels = [], examples = [], lastExample = -1, fetching = false, returning = false;
  // The tour keeps going; tiles are cached (maxTileCacheSize) so later loops reuse them.
  let loopFrom = 0, side = 0, boxes = [], announced = '';
  const LOOP = 80000, rank = {clear:0,none:0,'R-0':0,'R-1':4,'R-2':5,'R-3':6,HT:7,CLOSED:8};
  const pad = car ? 14 : 8;
  const hit = (r,[a,b,w,h],m=0) => r[0]<a+w+m && r[0]+r[2]>a-m && r[1]<b+h+m && r[1]+r[3]>b-m;
  const clock = ts => new Date(ts*1000).toLocaleTimeString([], {hour:'numeric',minute:'2-digit'});
  function rect(el) {
    const h = hero.getBoundingClientRect(), r = el.getBoundingClientRect();
    return [r.left-h.left,r.top-h.top,r.width,r.height];
  }
  const focused = () => document.activeElement?.matches('.pin:focus-visible,#tooltip button:focus-visible');
  const live = () => data && !data.stale && data.expires > now();
  const current = route => live() && route?.expires > now();
  const point = coords => map.project(coords);
  function inView(cam) {
    const p = point(cam.point), W = hero.clientWidth, H = hero.clientHeight;
    if (!(p.x > 40 && p.y > 40 && p.x < W-40 && p.y < H-40)) return false;
    return !(card && !card.hidden && hit([p.x-30,p.y-30,60,60],rect(card)));
  }

  function age(ts) {
    const minutes = Math.max(0, Math.floor((now()-ts)/60));
    if (!minutes) return 'just now';
    if (minutes < 60) return minutes+' min ago';
    if (minutes < 1440) return Math.floor(minutes/60)+' h ago';
    const days = Math.floor(minutes/1440);
    return days + (days === 1 ? ' day ago' : ' days ago');
  }

  function dismiss() {
    tip.hidden = true;
    shown = null;
    automatic = false;
    $('pins').querySelector('.active')?.classList.remove('active');
    leader(1);
  }

  function preview(cam, auto = false) {
    if (shown === cam) {
      automatic = automatic && auto;
      return;
    }
    dismiss();
    shown = cam;
    automatic = auto;
    const img = tip.querySelector('img'), frame = tip.querySelector('.frame'), note = frame.querySelector('span');
    img.hidden = true;
    img.removeAttribute('src');
    tip.hidden = false;
    tip.querySelector('strong').textContent = cam.name;
    const place = cam.name.split(/\s(?:at|near)\s/i).pop();
    const where = place !== cam.name ? cam.road+' near '+place : cam.road;
    $('location').textContent = where;
    $('location').hidden = where.toLowerCase().split(/\W+/).filter(w=>w && w!=='near').every(w=>cam.name.toLowerCase().includes(w));
    const old = now()-cam.ts > 7200;
    const when = cam.ts ? age(cam.ts) : '';
    // A 16:9 frame keeps the card's shape whether or not there is a picture; old pictures are muted and dated.
    frame.classList.toggle('muted',old || !cam.image || cam.offline);
    note.hidden = false;
    note.textContent = cam.offline ? 'Camera offline' : when ? 'Last image '+when : 'No recent image';
    $('frame-age').classList.toggle('muted',old || !cam.image);
    $('frame-age').textContent = cam.offline ? 'Camera offline'+(when?' · last image '+when:'') :
      when ? (old || !cam.image ? 'Last image ' : 'Image ') + when : 'No recent image';
    $('nearby').textContent = [names[cam.status] || '', cam.air == null ? '' : 'Air '+cam.air+' °F'].filter(Boolean).join(' · ');
    if (cam.image && !cam.offline) {
      img.alt = 'Road view from '+cam.name;
      img.onerror = () => {
        img.hidden = true;
        note.hidden = false;
        note.textContent = 'Image unavailable';
        $('frame-age').textContent = 'Image unavailable'+(when?' · last image '+when:'');
        if (automatic) dismiss();
      };
      img.onload = () => { note.hidden = true; draw(); };
      img.hidden = false;
      img.src = '/cam/'+encodeURIComponent(cam.id)+'/latest.jpg';
    }
    pins.find(p=>p.cam.id===cam.id)?.node.classList.add('active');
    draw();
  }

  function interact() {
    idle = performance.now()+6000;
    loopFrom = elapsed;
    if (returning) map.stop();
    if (automatic) dismiss();
    schedule();
  }
  // Only real map interaction pauses the tour; a cursor resting or passing over the hero does not.
  for (const event of ['pointerdown','wheel','keydown','focusin'])
    hero.addEventListener(event,interact,{passive:true});
  hero.addEventListener('keydown',e=>{ if (e.key==='Escape') dismiss(); });
  tip.querySelector('button').onclick = dismiss;
  terrain.addEventListener('click',dismiss);

  function makePin(cam) {
    const node = document.createElement('button');
    node.className = 'pin';
    node.setAttribute('aria-label',cam.name);
    node.setAttribute('aria-controls','tooltip');
    node.onpointerenter = e => {
      if (e.pointerType==='mouse' && !e.buttons) { interact(); preview(cam); }
    };
    node.onfocus = () => preview(cam);
    node.onclick = () => preview(cam);
    return node;
  }

  // Featured images: prefer cameras the agency publishes at 480 px or wider; tiny 320 px stills look broken
  // when shown large. Fall back to whatever exists.
  const sharp = list => { const s = list.filter(c=>(c.w||0) >= 480); return s.length ? s : list; };
  function tourExamples(cams, ts) {
    const fresh = sharp(cams.filter(c=>c.image && !c.offline && c.ts && ts-c.ts < 1800));
    const examples = [];
    // Keep the Echo frame for the closest approach, even if all the fresh images are on US-50.
    for (const [slot,x,y] of [[0,-120.33,39.316],[3,-120.03,38.813],[1,-120.18,39.33],[2,-120.08,38.98]]) {
      const distance = c => Math.hypot(c.point[0]-x,c.point[1]-y);
      const candidates = fresh.filter(c=>!examples.includes(c) && distance(c)<.38);
      examples[slot] = candidates.sort((a,b)=>distance(a)-distance(b))[0];
    }
    return examples;
  }

  function render() {
    const features = [];
    nextExpiry = Math.min(...[data.expires,data.lead?.ends,...data.routes.map(r=>r.expires)].filter(t=>t>now()));
    const routes = data.routes.filter(r=>r.key==='i80'||r.key==='us50tahoe'||r.key===data.lead?.route);
    for (const r of routes) {
      for (const [s,line] of r.segments) {
        const status = current(r) ? s : 'unknown';
        features.push({type:'Feature',properties:{status,color:color(status)},geometry:{type:'LineString',coordinates:line}});
      }
    }
    if (ready) map.getSource('roads').setData({type:'FeatureCollection',features});
    weather(data.weather);
    const event = data.lead;
    const valid = event && (!event.ends || event.ends > now()) && (event.rank <= 2 && event.rank > 0 ?
      now()-event.ts < 10800 : data.routes.some(r=>r.key===event.route && current(r)));
    lead = live() && valid ? event : null;
    card.querySelector('strong').textContent = lead?.headline || 'Sierra Nevada & Lake Tahoe';
    // With no legend on the map, the card names the colour in words and shows its swatch.
    card.style.setProperty('--state',color(lead ? lead.status : 'unknown'));
    const detail = lead?.status === 'R-2' && lead.source?.includes('Caltrans') ? '4WD/AWD exempt with four snow tires · ' : '';
    // Without a current lead, say what is known: when the last official report came in and its worst value.
    const reported = routes.filter(r=>r.ts), newest = Math.max(...reported.map(r=>r.ts));
    const worst = reported.filter(r=>r.last in rank).sort((a,b)=>rank[b.last]-rank[a.last] || b.ts-a.ts)[0];
    const lastValue = worst ? ' · '+worst.road+' '+(rank[worst.last] ? (rank[worst.last] > 6 ? names[worst.last].toLowerCase() : names[worst.last]) : 'no controls') : '';
    const unknownRoads = routes.some(r=>!current(r)) ? ' · Grey roads: no current report' : '';
    $('wx-line').textContent = live() && data.weather ? data.weather.headline : '';
    $('wx-line').hidden = !$('wx-line').textContent;
    card.querySelector('span').textContent = (lead ? detail+'Updated '+clock(lead.ts) :
      reported.length ? 'Last official report '+clock(newest)+lastValue+(live() ? '' : ' · updating…') : 'Current conditions unknown')+unknownRoads;
    const summary = routes.map(r=>(r.short || r.name)+': '+(current(r) ? r.summary : r.ts ? 'no official report, checked '+age(r.ts) : r.summary)).join('. ')+'.';
    $('pass-summary').textContent = summary;
    // Announce only when a status changes, not every time the clock ticks.
    const signature = (lead?.headline || '')+'|'+routes.map(r=>current(r) ? r.status : 'unknown').join(',');
    if (announced && signature !== announced) $('pass-live').textContent = (lead?.headline || 'Road status changed')+'. '+summary;
    announced = signature;
    const cams = data.cameras.filter(c=>routes.some(r=>r.key===c.route)).map(c=>({
      ...c,status:current(routes.find(r=>r.key===c.route)) ? c.status : 'unknown'
    }));
    feeds(cams);
    const active = pins.find(p=>p.node===document.activeElement)?.cam.id;
    // Cameras with a current picture claim space first where pins crowd (Donner, Truckee).
    pins = cams.map(cam=>({cam,node:makePin(cam)})).sort((a,b)=>b.cam.image-a.cam.image);
    $('pins').replaceChildren(...pins.map(p=>p.node));
    examples = tourExamples(cams,now());
    if (shown) {
      const replacement = cams.find(c=>c.id===shown.id);
      if (replacement && (!automatic || (replacement.image && now()-replacement.ts<1800))) preview(replacement,automatic);
      else dismiss();
    }
    draw();
    if (active) pins.find(p=>p.cam.id===active)?.node.focus({preventScroll:true});
  }

  // Live camera thumbnails in the status card: the freshest pictures nearest the lead problem spot
  // (or across the region when there is none). Frame URLs carry the capture time, so a new picture
  // replaces the old one and an unchanged one comes from cache.
  function feeds(cams) {
    const box = $('feeds');
    const at = lead?.point;
    const d = c => at ? Math.hypot((c.point[0]-at[0])*Math.cos(at[1]*Math.PI/180),c.point[1]-at[1]) : 0;
    const pick = sharp(cams.filter(c=>c.image && !c.offline && c.ts && now()-c.ts<7200))
      .sort((a,b)=>(lead && (a.route===lead.route)!==(b.route===lead.route) ? (a.route===lead.route ? -1 : 1) : 0) || d(a)-d(b) || b.ts-a.ts)
      .slice(0,car ? 2 : 3);
    box.hidden = !pick.length;
    box.replaceChildren(...pick.map(cam=>{
      const b = document.createElement('button');
      b.type = 'button';
      b.setAttribute('aria-label','Camera: '+cam.name);
      const img = document.createElement('img');
      img.alt = '';
      img.decoding = 'async';
      img.src = '/cam/'+encodeURIComponent(cam.id)+'/latest.jpg?t='+Math.round(cam.ts);
      img.onerror = () => b.remove();
      const label = document.createElement('span');
      label.textContent = (cam.name.split(/\s(?:at|near)\s/i).pop()).replace(/^(Hwy|SR|US|I)-?\s?\d+\s*/i,'')+' · '+age(cam.ts);
      b.append(img,label);
      b.onclick = () => { interact(); preview(cam,false); };
      return b;
    }));
  }

  async function refresh() {
    if (fetching) return;
    fetching = true;
    try {
      const response = await fetch('/api/v1/regions/sierra-tahoe/live', {signal:AbortSignal.timeout?.(12000)});
      if (!response.ok) throw Error();
      data = await response.json();
      lastFetch = now();
    } catch {
      if (data) data.stale = true;
      else card.querySelector('span').textContent = 'Reports unavailable';
    } finally {
      fetching = false;
    }
    if (data) render();
  }

  function crosses(x1,y1,x2,y2,r) {
    for (let t=.08; t<.95; t+=.06)
      if (hit([x1+(x2-x1)*t,y1+(y2-y1)*t,0,0],r,-2)) return true;
    return false;
  }

  // From the box's nearest edge to the point; hidden when too long or when it would cross another panel.
  function leader(i,coords,box,status,max) {
    const line = $('leaders').querySelectorAll('line')[i], dot = line.nextElementSibling;
    const p = ready && coords && box && point(coords);
    let show = p && p.x>0 && p.y>0 && p.x<hero.clientWidth && p.y<hero.clientHeight;
    if (show) {
      const [a,b,w,h] = box;
      const x1 = Math.min(Math.max(p.x,a),a+w), y1 = Math.min(Math.max(p.y,b),b+h);
      const length = Math.hypot(p.x-x1,p.y-y1);
      show = length>4 && length<=max && !boxes.some(r=>(r[0]!==a || r[1]!==b) && crosses(x1,y1,p.x,p.y,r));
      line.setAttribute('x1',x1);
      line.setAttribute('y1',y1);
    }
    line.style.display = dot.style.display = show ? '' : 'none';
    if (!show) return;
    line.setAttribute('x2',p.x);
    line.setAttribute('y2',p.y);
    dot.setAttribute('cx',p.x);
    dot.setAttribute('cy',p.y);
    dot.style.fill = color(status);
  }

  // Beside the projected pin, flipping sides to stay inside the hero and clear of the panels; else the CSS spot.
  function placeTip() {
    const W = hero.clientWidth, H = hero.clientHeight, p = shown && point(shown.point);
    const w = tip.offsetWidth, h = tip.offsetHeight, gap = 26, m = 12;
    const fits = r => r[0]>=m && r[1]>=m && r[0]+r[2]<=W-m && r[1]+r[3]<=H-m && !boxes.some(b=>hit(r,b,6));
    if (p && W>700 && p.x>0 && p.y>0 && p.x<W && p.y<H) {
      const y = Math.min(Math.max(m,p.y-h/2),H-h-m), x = Math.min(Math.max(m,p.x-w/2),W-w-m);
      // Beside, above or below the pin, then the four diagonals (panels often take the straight sides).
      const options = [[p.x+gap,y],[p.x-gap-w,y],[x,p.y-gap-h],[x,p.y+gap],
        [p.x+gap,p.y+gap],[p.x-gap-w,p.y+gap],[p.x+gap,p.y-gap-h],[p.x-gap-w,p.y-gap-h]];
      for (const i of [side,0,1,2,3,4,5,6,7]) {
        const r = [...options[i],w,h];
        if (!fits(r)) continue;
        side = i;
        Object.assign(tip.style,{left:r[0]+'px',top:r[1]+'px',right:'auto',bottom:'auto'});
        return r;
      }
      // Nothing is completely clear: still keep the card next to its pin (clamped inside the map),
      // choosing the side that covers the fewest panels, so it never detaches to a corner.
      const clamp = ([x0,y0]) => [Math.min(Math.max(m,x0),W-w-m),Math.min(Math.max(m,y0),H-h-m),w,h];
      // Never cover the status card or the setup panel; small overlaps with labels are fine.
      const keep = [card,hero.querySelector('.setup')].filter(el=>el && !el.hidden && el.offsetWidth).map(rect);
      const best = options.map(clamp).map((r,i)=>({r,i,n:boxes.filter(b=>hit(r,b,6)).length}))
        .filter(o=>!keep.some(k=>hit(o.r,k,8)))
        .sort((a,b)=>a.n-b.n || (a.i===side ? -1 : b.i===side ? 1 : a.i-b.i))[0];
      if (best) {
        side = best.i;
        Object.assign(tip.style,{left:best.r[0]+'px',top:best.r[1]+'px',right:'auto',bottom:'auto'});
        return best.r;
      }
    }
    Object.assign(tip.style,{left:'',top:'',right:'',bottom:''});
    return rect(tip);
  }

  function draw() {
    if (!ready) return;
    const used = [], size = car?56:44, W = hero.clientWidth, H = hero.clientHeight;
    const panels = [card,hero.querySelector('.setup'),hero.querySelector('h1'),
      hero.querySelector('header'),hero.querySelector('.maplibregl-ctrl-attrib')];
    boxes = panels.filter(el=>el && !el.hidden && el.offsetWidth).map(rect);
    const tipBox = tip.hidden ? null : placeTip();
    const blocked = tipBox ? [...boxes,tipBox] : boxes;
    const placed = [];
    for (const label of labels) {
      const {node,coords} = label;
      const {x,y} = point(coords);
      const box = [x-label.w/2,y-label.h*(label.lake?.5:1.45),label.w,label.h];
      node.hidden = x<0 || y<0 || x>W || y>H || blocked.some(b=>hit(box,b,pad)) ||
        placed.some(([a,b])=>Math.abs(a-x)<(car?174:125) && Math.abs(b-y)<45);
      if (node.hidden) continue;
      placed.push([x,y]);
      node.style.left = x+'px';
      node.style.top = y+'px';
    }
    for (const {node,cam} of pins) {
      const {x,y} = point(cam.point);
      const hidden = x<size/2 || y<size/2 || x>W-size/2 || y>H-size ||
        blocked.some(([a,b,w,h])=>x>a-20 && x<a+w+20 && y>b-20 && y<b+h+20) ||
        placed.some(([a,b])=>Math.abs(x-a)<55 && y<b-6 && y>b-55) ||
        used.some(([a,b])=>Math.hypot(x-a,y-b)<size*2);
      node.hidden = hidden && document.activeElement!==node && cam!==shown;
      if (!node.hidden) {
        used.push([x,y]);
        node.style.left=x+'px';
        node.style.top=y+'px';
      }
    }
    leader(0,lead?.point,boxes[0],lead?.status,Infinity);
    leader(1,shown?.point,tipBox,shown?.status,160);
  }

  // Periodic Catmull-Rom interpolation through Donner, Truckee, Tahoe and Echo Summit.
  function view(ms) {
    const step = ms/20000, i = Math.floor(step)%4, t = step%1;
    const [x,y,bearing,pitch] = path[i].map((b,j)=>{
      const a=path[(i+3)%4][j], c=path[(i+1)%4][j], d=path[(i+2)%4][j];
      return b+.5*t*((c-a)+t*((2*a-5*b+4*c-d)+t*(3*(b-c)+d-a)));
    });
    const narrow = hero.clientWidth<700;
    const zoom = Math.min(9.65,9.3+Math.log2(Math.max(.64,hero.clientHeight/800)));
    return {center:narrow ? [x+.08,y+.14] : [x,y],zoom,bearing,pitch};
  }

  // Snow particles are made here from the coarse cells (no bytes): two jittered sets that fall and fade in turn.
  let snowing = false;
  function weather(wx) {
    if (!ready) return;
    const cells = live() && wx?.cells || [];
    const point = ([x,y],props) => ({type:'Feature',properties:props,geometry:{type:'Point',coordinates:[x,y]}});
    map.getSource('wx').setData({type:'FeatureCollection',features:cells.map(([x,y,kind,level])=>point([x,y],{kind,level}))});
    const flakes = [];
    let seed = 7;
    const random = () => (seed = seed*16807 % 2147483647)/2147483647;
    for (const [x,y,kind,level] of cells) if (kind==='snow')
      for (let i=0; i<Math.round(60*level); i++) flakes.push(point([x+(random()-.5)*.22,y+(random()-.5)*.18],{set:i%2}));
    map.getSource('flakes').setData({type:'FeatureCollection',features:flakes});
    snowing = flakes.length>0;
    for (const i of [0,1]) map.setLayoutProperty('wx-flakes-'+i,'visibility',snowing && !slow() ? 'visible' : 'none');
    if (snowing) fall(performance.now());
  }
  function fall(time) {
    if (!snowing || slow()) return;
    for (const i of [0,1]) {
      const phase = (time/2600 + i/2) % 1;
      map.setPaintProperty('wx-flakes-'+i,'circle-translate',[Math.sin(phase*6.28)*4,-14+phase*28]);
      map.setPaintProperty('wx-flakes-'+i,'circle-opacity',.8*Math.sin(phase*Math.PI));
    }
  }

  function schedule() {
    cancelAnimationFrame(raf);
    if (!ready || !visible || document.hidden || paused || slow()) return;
    raf = requestAnimationFrame(tick);
  }
  function tick(time) {
    schedule();
    if (snowing && time-last >= 40) fall(time);
    if (time < idle || focused() || returning || map.isMoving()) { last=time; return; }
    if (time-last < 40) return;
    if (shown && !automatic) dismiss();
    elapsed += Math.min(250,time-last);
    last=time;
    const v = view(elapsed);
    if (Math.abs(map.getZoom()-v.zoom)>.05 || Math.abs(map.getCenter().lng-v.center[0])>.01 ||
        Math.abs(map.getCenter().lat-v.center[1])>.01 || Math.abs(map.getBearing()-v.bearing)>1) {
      returning = true;
      map.once('moveend',()=>{ returning=false; });
      map.easeTo({...v,duration:2200});
      return;
    }
    map.jumpTo(v);
    const moment = elapsed%80000;
    const slot = [4000,22500,40500,56500].findIndex(start=>moment>=start && moment<6700+start);
    if (slot!==lastExample) {
      lastExample = slot;
      if (automatic) dismiss();
      const cam = examples[slot];
      // Tour previews only for cameras on screen and clear of the status card, so the card points at its pin.
      if (cam && now()-cam.ts<1800 && inView(cam)) preview(cam,true);
    }
  }

  function sync() {
    if (slow() || !visible || document.hidden) {
      if (automatic) dismiss();
      if (returning) map.stop();
    } else last = performance.now();
    if (visible && !document.hidden && !started) {
      started=true;
      requestAnimationFrame(()=>requestAnimationFrame(()=>init().catch(()=>{})));
    }
    if (visible && !document.hidden) {
      if (data && now()>=nextExpiry) render();
      if (now()-lastFetch>=60) refresh();
    }
    schedule();
  }


  async function style() {
    const response = await fetch('https://tiles.openfreemap.org/styles/dark');
    const dark = await response.json();
    const layers = dark.layers.filter(l=>['background','fill','line'].includes(l.type) &&
      ['water','transportation','boundary',undefined].includes(l['source-layer']) && !l.paint?.['fill-pattern'] && !l.paint?.['line-pattern']);
    const water = layers.find(l=>l['source-layer']==='water' && l.type==='fill');
    if (!water) throw Error('Missing water layer');
    const key = water.source;
    const source = dark.sources[key];
    const tiles = source.tiles || (await (await fetch(source.url)).json()).tiles;
    const dem = {type:'raster-dem',encoding:'terrarium',tileSize:256,maxzoom:13,bounds,
      tiles:['https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png']};
    const base = layers.filter(l=>l.source===key).map(l=>({...l,paint:l.type==='fill'?
      {'fill-color':'#082638'}:{'line-color':'#859297','line-width':.85,'line-opacity':.42}}));
    return {
      version:8,
      sources:{[key]:{type:'vector',tiles,bounds,maxzoom:11},dem,shade:{...dem,tileSize:256},
        roads:{type:'geojson',data:{type:'FeatureCollection',features:[]}},
        wx:{type:'geojson',data:{type:'FeatureCollection',features:[]}},
        flakes:{type:'geojson',data:{type:'FeatureCollection',features:[]}}},
      terrain:{source:'dem',exaggeration:1.5},
      sky:{'sky-color':'#0a1017','horizon-color':'#283842','fog-color':'#1e282f','fog-ground-blend':.25},
      layers:[
        {id:'base',type:'background',paint:{'background-color':'#353d40'}},
        {id:'relief',type:'hillshade',source:'shade',paint:{'hillshade-exaggeration':.86,
          'hillshade-highlight-color':'#ced4d6','hillshade-shadow-color':'#06090c','hillshade-accent-color':'#14191d',
          'hillshade-illumination-direction':315,'hillshade-illumination-anchor':'map'}},
        ...base,
        // Weather as part of the terrain, not a radar tile: a soft storm shadow and brightened snow cover draped on
        // the ground, then low cloud/fog banks over the roads and falling snow where it is snowing now.
        {id:'wx-shadow',type:'circle',source:'wx',filter:['!=',['get','kind'],'fog'],paint:{
          'circle-radius':['interpolate',['linear'],['zoom'],8,50,11,190],'circle-color':'#000','circle-blur':1,
          'circle-opacity':['*',.22,['get','level']],'circle-translate':[22,26],'circle-pitch-alignment':'map'}},
        {id:'wx-cover',type:'circle',source:'wx',filter:['==',['get','kind'],'snow'],paint:{
          'circle-radius':['interpolate',['linear'],['zoom'],8,36,11,140],'circle-color':'#eef6ff','circle-blur':1,
          'circle-opacity':['*',.3,['get','level']],'circle-pitch-alignment':'map'}},
        {id:'casing',type:'line',source:'roads',paint:{'line-width':7,'line-color':'#05090b','line-opacity':.7}},
        {id:'unknown',type:'line',source:'roads',filter:['==','status','unknown'],layout:{'line-join':'round','line-cap':'round'},
          paint:{'line-width':3.5,'line-opacity':.7,'line-color':color('unknown')}},
        {id:'reports',type:'line',source:'roads',filter:['!=','status','unknown'],layout:{'line-join':'round','line-cap':'round'},
          paint:{'line-width':4.5,'line-color':['get','color']}},
        {id:'wx-cloud',type:'circle',source:'wx',paint:{
          'circle-radius':['interpolate',['linear'],['zoom'],8,60,11,230],'circle-blur':1,'circle-pitch-alignment':'map',
          'circle-color':['match',['get','kind'],'rain','#a9bccb','#e4ecf1'],
          'circle-opacity':['*',['match',['get','kind'],'fog',.4,.28],['get','level']]}},
        ...[0,1].map(i=>({id:'wx-flakes-'+i,type:'circle',source:'flakes',filter:['==',['get','set'],i],
          paint:{'circle-radius':1.7,'circle-color':'#fff','circle-opacity':0,'circle-translate':[0,0]}}))
      ]};
  }

  async function init() {
    if (!window.WebGL2RenderingContext) return;
    const probe = document.createElement('canvas').getContext('webgl2');
    if (!probe) return;
    probe.getExtension('WEBGL_lose_context')?.loseContext();
    const cdn='/static/vendor/maplibre-gl-5.6.2/maplibre-gl.';
    const css = Object.assign(document.createElement('link'),{rel:'stylesheet',href:cdn+'css'});
    document.head.append(css);
    const library = new Promise((resolve,reject)=>{
      document.head.append(Object.assign(document.createElement('script'),{src:cdn+'js',onload:resolve,onerror:reject}));
    });
    const [mapStyle] = await Promise.all([style(),library]);
    // Opens on the tour's first 3D frame, centred as on wide screens, so it matches the still exactly (see landing.html).
    map = new maplibregl.Map({container:terrain,style:mapStyle,...view(0),center:path[0].slice(0,2),maxZoom:11,minZoom:8,
      maxPitch:56,renderWorldCopies:false,
      attributionControl:false,scrollZoom:false,keyboard:false,cooperativeGestures:true,fadeDuration:0,
      pixelRatio:Math.min(devicePixelRatio,car?1.5:2),maxTileCacheSize:240});
    // Licence-required map credit as MapLibre's compact "ⓘ" control (the poster keeps its small text credit).
    // Map credits (OpenStreetMap, OpenMapTiles, OpenFreeMap, Mapzen terrain) are in the page footer.
    map.getCanvas().tabIndex=-1;
    labels = [['Donner Pass',-120.33,39.316],['Truckee',-120.18,39.33],['Reno',-119.814,39.53],
      ['Lake\nTahoe',-120.035,39.094,'lake'],['South Lake Tahoe',-119.97,38.92],['Echo Summit',-120.03,38.81],
      ['I-80',-120.63,39.282,'shield'],['US-50',-120.38,38.765,'shield']].map(([name,x,y,kind])=>{
        const node = document.createElement('span');
        node.textContent=name;
        node.className=kind || '';
        $('labels').append(node);
        return {node,coords:[x,y],w:node.offsetWidth,h:node.offsetHeight,lake:kind==='lake'};
      });
    map.on('dragend',()=>{
      const {lng,lat}=map.getCenter();
      if (lng<bounds[0] || lng>bounds[2] || lat<bounds[1] || lat>bounds[3]) map.jumpTo(view(elapsed));
    });
    map.on('move',draw);
    map.on('resize',draw);
    map.on('webglcontextlost',()=>{
      ready=false;
      terrain.classList.remove('ready');
      $('pins').hidden=$('labels').hidden=$('leaders').hidden=true;
      schedule();
    });
    // Reveal only once the first full frame (terrain, hillshade, roads) has rendered, so the poster
    // cross-fades into a finished map instead of flashing through a half-drawn one. 'idle' can lag on
    // slow tile hosts, so fall back a few seconds after 'load'.
    let revealed=false;
    const reveal=()=>{
      if (revealed) return;
      revealed=true;
      ready=true;
      terrain.classList.add('ready');
      if (data) render();
      draw();
      sync();
    };
    map.once('idle',reveal);
    map.once('load',()=>setTimeout(reveal,4000));
  }

  document.addEventListener('visibilitychange',sync);
  reduced.addEventListener('change',sync);
  navigator.connection?.addEventListener('change',sync);
  new IntersectionObserver(([entry])=>{
    visible=entry.isIntersecting;
    sync();
  }).observe(hero);
  setInterval(()=>{
    if (!visible || document.hidden) return;
    if (data && now()>=nextExpiry) render();
    if (now()-lastFetch>=60) refresh();
  },10000);
})();
