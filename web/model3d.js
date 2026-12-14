// Farsight 3D character viewer (Phase 9): a small WebGL renderer, no library.
// It draws the recipe from GET /api/{realm}/character/{name}/model: the body model with the chosen
// geosets, a body texture built from layers on a canvas, hair/fur/cape textures, and the item models
// (helm, shoulders, weapons, shield) placed at the body's attachment points. Models and textures are
// converted from the client by data/extract_models.py; nothing here is client data.
"use strict";

window.Farsight3D = (() => {
  const VS = `attribute vec3 p; attribute vec3 n; attribute vec2 uv;
    uniform mat4 mvp; uniform mat4 model; varying vec3 vn; varying vec2 vuv;
    void main() { gl_Position = mvp * model * vec4(p, 1.0); vn = mat3(model) * n; vuv = uv; }`;
  const FS = `precision mediump float; varying vec3 vn; varying vec2 vuv;
    uniform sampler2D tex; uniform float alphaTest; uniform float unlit; uniform float alpha;
    void main() {
      vec4 c = texture2D(tex, vuv);
      if (c.a < alphaTest) discard;
      vec3 l = normalize(vec3(0.6, 0.35, 0.75));
      float d = max(dot(normalize(vn), l), 0.0);
      float k = unlit > 0.5 ? 1.0 : 0.45 + 0.7 * d;
      gl_FragColor = vec4(c.rgb * k, c.a * alpha);
    }`;

  // ---- 4x4 matrices, column-major (GL)
  const ident = () => [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
  function mul(a, b) {
    const o = new Array(16).fill(0);
    for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) o[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k];
    return o;
  }
  function persp(fov, asp, n, f) {
    const t = 1 / Math.tan(fov / 2);
    return [t / asp, 0, 0, 0, 0, t, 0, 0, 0, 0, (f + n) / (n - f), -1, 0, 0, 2 * f * n / (n - f), 0];
  }
  function lookAt(e, c, up) {
    const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
    const nrm = (v) => { const l = Math.hypot(...v) || 1; return v.map((x) => x / l); };
    const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
    const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
    const z = nrm(sub(e, c)), x = nrm(cross(up, z)), y = cross(z, x);
    return [x[0], y[0], z[0], 0, x[1], y[1], z[1], 0, x[2], y[2], z[2], 0, -dot(x, e), -dot(y, e), -dot(z, e), 1];
  }
  const rowToCol = (m) => [0, 1, 2, 3].flatMap((c) => [m[c], m[4 + c], m[8 + c], m[12 + c]]);

  const loadImg = (url) => new Promise((ok) => {
    if (!url) return ok(null);
    const i = new Image();
    i.onload = () => ok(i);
    i.onerror = () => ok(null);
    i.src = url;
  });

  async function loadModel(url) {
    const meta = await fetch(url, { credentials: "same-origin" }).then((r) => { if (!r.ok) throw new Error(`${r.status} ${url}`); return r.json(); });
    const bin = await fetch(url.replace(/\.json$/, ".bin"), { credentials: "same-origin" }).then((r) => r.arrayBuffer());
    const n = meta.vertices, o = meta.offsets;
    return {
      meta,
      pos: new Float32Array(bin, o.positions, 3 * n), nrm: new Float32Array(bin, o.normals, 3 * n),
      uv: new Float32Array(bin, o.uvs, 2 * n), idx: new Uint16Array(bin, o.indices, meta.indices),
    };
  }

  async function bodyTexture(rec) {
    const L = rec.layout, cv = document.createElement("canvas");
    cv.width = L.w; cv.height = L.h;
    const g = cv.getContext("2d");
    const imgs = await Promise.all(rec.body.map((b) => loadImg(b.file)));
    rec.body.forEach((b, i) => {
      const im = imgs[i];
      if (!im) return;
      if (b.region == null) g.drawImage(im, 0, 0, L.w, L.h);
      else {
        const s = L.sections[b.region];
        if (s) g.drawImage(im, s[0], s[1], s[2], s[3]);
      }
    });
    return cv;
  }

  function mount(el, rec) {
    el.innerHTML = "";
    const cv = document.createElement("canvas");
    cv.className = "model3d";
    el.appendChild(cv);
    const gl = cv.getContext("webgl", { antialias: true, premultipliedAlpha: false });
    if (!gl) { el.innerHTML = `<p class="muted">This browser has no WebGL.</p>`; return null; }
    const sh = (t, src) => { const s = gl.createShader(t); gl.shaderSource(s, src); gl.compileShader(s); if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s)); return s; };
    const prog = gl.createProgram();
    gl.attachShader(prog, sh(gl.VERTEX_SHADER, VS));
    gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, FS));
    gl.linkProgram(prog);
    gl.useProgram(prog);
    const A = { p: gl.getAttribLocation(prog, "p"), n: gl.getAttribLocation(prog, "n"), uv: gl.getAttribLocation(prog, "uv") };
    const U = Object.fromEntries(["mvp", "model", "tex", "alphaTest", "unlit", "alpha"].map((k) => [k, gl.getUniformLocation(prog, k)]));
    const white = texFrom(null);
    const meshes = [];
    let center = [0, 0, 1], radius = 1.5, yaw = 0, pitch = 0.12, dist = 3.2;

    function texFrom(src) {
      const t = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, t);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      if (src) gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, src);
      else gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([200, 200, 200, 255]));
      const pot = src && !(src.width & (src.width - 1)) && !(src.height & (src.height - 1));
      if (pot) gl.generateMipmap(gl.TEXTURE_2D);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, pot ? gl.LINEAR_MIPMAP_LINEAR : gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      const wrap = pot ? gl.REPEAT : gl.CLAMP_TO_EDGE;
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, wrap);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, wrap);
      return t;
    }
    function upload(m) {
      const buf = (data, kind = gl.ARRAY_BUFFER) => { const b = gl.createBuffer(); gl.bindBuffer(kind, b); gl.bufferData(kind, data, gl.STATIC_DRAW); return b; };
      return { p: buf(m.pos), n: buf(m.nrm), uv: buf(m.uv), i: buf(m.idx, gl.ELEMENT_ARRAY_BUFFER) };
    }
    // batches to draw, with their texture: texFor(textureIndex) -> GL texture or null (skip)
    function addMesh(m, matrix, texFor, keep) {
      const bufs = upload(m);
      const draws = [];
      for (const b of m.meta.batches) {
        if (keep && !keep(b)) continue;
        const t = texFor(b.texture);
        if (t === null) continue;
        draws.push({ ...b, tex: t || white });
      }
      draws.sort((a, b) => (a.blend > 1) - (b.blend > 1) || a.priority - b.priority || a.layer - b.layer);
      meshes.push({ bufs, draws, matrix: rowToCol(matrix) });
    }

    async function build() {
      const [body, bodyTex] = await Promise.all([loadModel(rec.model), bodyTexture(rec)]);
      const T = { 1: texFrom(bodyTex) };
      for (const [k, url] of Object.entries(rec.textures || {})) { const im = await loadImg(url); T[k] = im ? texFrom(im) : undefined; }
      const fixed = {};
      for (const [k, url] of Object.entries(rec.files || {})) { const im = await loadImg(url); if (im) fixed[k] = texFrom(im); }
      const geos = new Set(rec.geosets);
      addMesh(body, [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], (ti) => {
        const t = body.meta.textures[ti];
        if (!t) return undefined;
        if (t.type === 0) return fixed[ti] ?? null;
        if (t.type in T) return T[t.type] ?? null;
        return null;            // other replaceable types (monster skins, ...) are not used by characters
      }, (b) => geos.has(b.submesh));
      const bb = body.meta.bounds;
      center = [(bb[0][0] + bb[1][0]) / 2, (bb[0][1] + bb[1][1]) / 2, (bb[0][2] + bb[1][2]) / 2];
      radius = Math.max(bb[1][2] - bb[0][2], 1);
      dist = radius * 1.55;
      for (const it of rec.items) {
        const att = body.meta.attachments[String(it.attach)];
        if (!att) continue;
        try {
          const m = await loadModel(it.model);
          const im = await loadImg(it.texture);
          const itex = im ? texFrom(im) : undefined;
          const ifixed = {};
          for (const [k, url] of Object.entries(it.files || {})) { const x = await loadImg(url); if (x) ifixed[k] = texFrom(x); }
          addMesh(m, att, (ti) => {
            const t = m.meta.textures[ti];
            if (!t) return undefined;
            if (t.type === 0) return ifixed[ti] ?? undefined;
            if (t.type === 2) return itex;
            return undefined;
          });
        } catch (e) { console.warn("item model", it.model, e); }
      }
      draw();
    }

    function draw() {
      const w = cv.clientWidth, h = cv.clientHeight, dpr = devicePixelRatio || 1;
      if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
      gl.viewport(0, 0, cv.width, cv.height);
      gl.clearColor(0.06, 0.07, 0.09, 1);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.enable(gl.DEPTH_TEST);
      gl.disable(gl.CULL_FACE);
      const eye = [center[0] + dist * Math.cos(pitch) * Math.cos(yaw), center[1] + dist * Math.cos(pitch) * Math.sin(yaw), center[2] + dist * Math.sin(pitch)];
      const vp = mul(persp(0.75, cv.width / cv.height, 0.05, 100), lookAt(eye, center, [0, 0, 1]));
      gl.uniformMatrix4fv(U.mvp, false, vp);
      for (const pass of [0, 1]) {
        for (const m of meshes) {
          gl.uniformMatrix4fv(U.model, false, m.matrix);
          gl.bindBuffer(gl.ARRAY_BUFFER, m.bufs.p); gl.enableVertexAttribArray(A.p); gl.vertexAttribPointer(A.p, 3, gl.FLOAT, false, 0, 0);
          gl.bindBuffer(gl.ARRAY_BUFFER, m.bufs.n); gl.enableVertexAttribArray(A.n); gl.vertexAttribPointer(A.n, 3, gl.FLOAT, false, 0, 0);
          gl.bindBuffer(gl.ARRAY_BUFFER, m.bufs.uv); gl.enableVertexAttribArray(A.uv); gl.vertexAttribPointer(A.uv, 2, gl.FLOAT, false, 0, 0);
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, m.bufs.i);
          for (const d of m.draws) {
            const blended = d.blend > 1;
            if (blended !== (pass === 1)) continue;
            gl.bindTexture(gl.TEXTURE_2D, d.tex);
            gl.uniform1i(U.tex, 0);
            gl.uniform1f(U.alphaTest, d.blend === 1 ? 0.5 : (blended ? 0.01 : -1));
            gl.uniform1f(U.unlit, d.material_flags & 1 ? 1 : 0);
            gl.uniform1f(U.alpha, 1);
            if (blended) {
              gl.enable(gl.BLEND);
              gl.depthMask(false);
              if (d.blend === 3 || d.blend === 4) gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
              else gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
            } else { gl.disable(gl.BLEND); gl.depthMask(true); }
            gl.drawElements(gl.TRIANGLES, d.count, gl.UNSIGNED_SHORT, d.start * 2);
          }
        }
      }
      gl.depthMask(true);
    }

    // orbit: drag to turn, wheel to zoom
    let drag = null;
    cv.addEventListener("pointerdown", (e) => { drag = [e.clientX, e.clientY, yaw, pitch]; cv.setPointerCapture(e.pointerId); });
    cv.addEventListener("pointermove", (e) => {
      if (!drag) return;
      yaw = drag[2] - (e.clientX - drag[0]) * 0.01;
      pitch = Math.max(-1.2, Math.min(1.2, drag[3] + (e.clientY - drag[1]) * 0.01));
      draw();
    });
    cv.addEventListener("pointerup", () => { drag = null; });
    cv.addEventListener("wheel", (e) => { e.preventDefault(); dist = Math.max(radius * 0.4, Math.min(radius * 4, dist * (e.deltaY > 0 ? 1.1 : 0.9))); draw(); }, { passive: false });
    new ResizeObserver(() => meshes.length && draw()).observe(cv);
    return build();
  }

  return { mount };
})();
