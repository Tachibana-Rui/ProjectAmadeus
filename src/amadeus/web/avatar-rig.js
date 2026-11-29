/* Authorable skeletal skinning on the pinned full-body Cubism model. */
'use strict';

(() => {
  const radians = degrees => degrees * Math.PI / 180;
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
  const smooth = value => { const x = clamp(value, 0, 1); return x * x * (3 - 2 * x); };
  const mix = (a, b, weight) => a + (b - a) * weight;
  const identity = () => [1, 0, 0, 1, 0, 0];
  const translate = (x, y) => [1, 0, 0, 1, x, y];
  const rotate = angle => { const c = Math.cos(angle), s = Math.sin(angle); return [c, s, -s, c, 0, 0]; };
  const multiply = (a, b) => [a[0] * b[0] + a[2] * b[1], a[1] * b[0] + a[3] * b[1], a[0] * b[2] + a[2] * b[3], a[1] * b[2] + a[3] * b[3], a[0] * b[4] + a[2] * b[5] + a[4], a[1] * b[4] + a[3] * b[5] + a[5]];
  const transform = (matrix, x, y) => [matrix[0] * x + matrix[2] * y + matrix[4], matrix[1] * x + matrix[3] * y + matrix[5]];

  function extent(points) {
    const bounds = {left: Infinity, right: -Infinity, bottom: Infinity, top: -Infinity};
    for (let i = 0; i < points.length; i += 2) {
      bounds.left = Math.min(bounds.left, points[i]); bounds.right = Math.max(bounds.right, points[i]);
      bounds.bottom = Math.min(bounds.bottom, points[i + 1]); bounds.top = Math.max(bounds.top, points[i + 1]);
    }
    return bounds;
  }

  function inside(mesh, x, y) {
    const p = mesh.positions, indices = mesh.indices;
    for (let i = 0; i < indices.length; i += 3) {
      const a = indices[i] * 2, b = indices[i + 1] * 2, c = indices[i + 2] * 2;
      const ux = p[b] - p[a], uy = p[b + 1] - p[a + 1], vx = p[c] - p[a], vy = p[c + 1] - p[a + 1];
      const determinant = ux * vy - uy * vx;
      if (Math.abs(determinant) < 1e-12) continue;
      const tx = x - p[a], ty = y - p[a + 1];
      const u = (tx * vy - ty * vx) / determinant, v = (ux * ty - uy * tx) / determinant;
      if (u >= -1e-5 && v >= -1e-5 && u + v <= 1.00001) return true;
    }
    return false;
  }

  function denseGeometry(source, sourceUvs, sourceIndices, divisions) {
    if (divisions <= 1) return {rest: new Float32Array(source), uvs: new Float32Array(sourceUvs), indices: new Uint16Array(sourceIndices)};
    const points = [], uvs = [], triangles = [];
    for (let k = 0; k < sourceIndices.length; k += 3) {
      const ia = sourceIndices[k] * 2, ib = sourceIndices[k + 1] * 2, ic = sourceIndices[k + 2] * 2;
      const rows = [];
      for (let i = 0; i <= divisions; i++) {
        rows[i] = [];
        for (let j = 0; j <= divisions - i; j++) {
          const b = i / divisions, c = j / divisions, a = 1 - b - c;
          rows[i][j] = points.length / 2;
          points.push(a * source[ia] + b * source[ib] + c * source[ic], a * source[ia + 1] + b * source[ib + 1] + c * source[ic + 1]);
          uvs.push(a * sourceUvs[ia] + b * sourceUvs[ib] + c * sourceUvs[ic], a * sourceUvs[ia + 1] + b * sourceUvs[ib + 1] + c * sourceUvs[ic + 1]);
        }
      }
      for (let i = 0; i < divisions; i++) for (let j = 0; j < divisions - i; j++) {
        triangles.push(rows[i][j], rows[i + 1][j], rows[i][j + 1]);
        if (j < divisions - i - 1) triangles.push(rows[i + 1][j], rows[i + 1][j + 1], rows[i][j + 1]);
      }
    }
    if (points.length / 2 > 65535) throw new Error('avatar_rig_mesh_too_dense');
    return {rest: new Float32Array(points), uvs: new Float32Array(uvs), indices: new Uint16Array(triangles)};
  }

  function sleeveGeometry(dense) {
    // The original atlas paints sleeves and coat in one image. Separate the
    // UV triangles at the underarm, rather than stretching that entire painted
    // connection into a web when an elbow bends. The body plate and sleeve cap
    // overlap slightly, just as layered source artwork would.
    const clip = (polygon, distance) => {
      if (!polygon.length) return [];
      const output = [];
      let previous = polygon[polygon.length - 1], before = distance(previous);
      for (const point of polygon) {
        const after = distance(point);
        if ((before >= 0) !== (after >= 0)) {
          const weight = before / (before - after);
          output.push(previous.map((value, i) => mix(value, point[i], weight)));
        }
        if (after >= 0) output.push(point);
        previous = point; before = after;
      }
      return output;
    };
    const intersect = (polygon, planes) => planes.reduce((result, plane) => clip(result, plane), polygon);
    const rest = [], uvs = [], indices = [], zones = [];
    const bottom = -.13, sleeveBottom = -.055, top = .44;
    const inner = point => .075 + .075 * clamp((.414 - point[1]) / .452, 0, 1);
    const emit = (polygon, zone) => {
      if (polygon.length < 3) return;
      const first = rest.length / 2;
      for (const point of polygon) { rest.push(point[0], point[1]); uvs.push(point[2], point[3]); zones.push(zone); }
      for (let i = 1; i < polygon.length - 1; i++) indices.push(first, first + i, first + i + 1);
    };
    const triangles = [];
    for (let i = 0; i < dense.indices.length; i += 3) triangles.push(Array.from(dense.indices.slice(i, i + 3)).map(index => [dense.rest[index * 2], dense.rest[index * 2 + 1], dense.uvs[index * 2], dense.uvs[index * 2 + 1]]));
    // Body first, then the two independent sleeves, so folded forearms remain
    // in front of the torso without altering the model's other layer order.
    for (const polygon of triangles) {
      emit(intersect(polygon, [p => bottom - p[1]]), 'body');
      emit(intersect(polygon, [p => p[1] - top]), 'body');
      // Remove the baked hanging cuffs all the way to their lower edge. The
      // coat's stationary side narrows at the waist, then joins its skirt flare
      // continuously; those discarded cuff pixels must not become a third arm.
      const bands = [
        {bottom: .08, top, edge: y => .1587 - .1659 * y},
        {bottom: -.06, top: .08, edge: y => .1406 + .06 * y},
        {bottom, top: -.06, edge: y => .1044285714 - .5428571429 * y},
      ];
      for (const band of bands) emit(intersect(polygon, [p => p[1] - band.bottom, p => band.top - p[1], p => band.edge(p[1]) - p[0], p => band.edge(p[1]) + p[0]]), 'body');
    }
    for (const side of ['L', 'R']) {
      const sign = side === 'L' ? -1 : 1;
      for (const polygon of triangles) emit(intersect(polygon, [p => p[1] - sleeveBottom, p => top - p[1], p => sign * p[0] - inner(p) + .010]), side);
    }
    if (rest.length / 2 > 65535) throw new Error('avatar_rig_mesh_too_dense');
    return {rest: new Float32Array(rest), uvs: new Float32Array(uvs), indices: new Uint16Array(indices), zones};
  }

  function create(runtime, config) {
    if (!runtime?.drawables || config?.version !== 1 || !config.bones || !config.clips) throw new Error('avatar_rig_invalid');
    const definitions = config.bones, names = Object.keys(definitions);
    const bodyParts = new Set(config.body_parts);
    const subdivide = new Set(config.subdivide_meshes);
    const drawables = runtime.drawables, parts = runtime.core.parts.ids;
    const defaultFace = new Float32Array(runtime.parameters.defaultValues);
    const parameterIndex = new Map(runtime.parameters.ids.map((id, i) => [id, i]));
    const joints = {}, world = {}, skin = {};
    const faceBounds = {left: -.075, right: .075, bottom: .459, top: .677};
    let expression = 'neutral', lastElapsed = 0, transition = 1, time = 0, disposed = false;
    let livePose = {}, fromPose = {}, liveFace = new Float32Array(defaultFace), fromFace = new Float32Array(defaultFace);
    let tailAngle = 0, tailVelocity = 0;

    function torsoWeights(y) {
      const spine = smooth((y + .035) / .34);
      return [['pelvis', 1 - spine], ['spine', spine]];
    }

    function weightsFor(mesh, x, y, zone) {
      if (mesh.id === 'ArtMesh17') return [['handR', 1]];
      if (mesh.id === 'ArtMesh18') return [['handL', 1]];
      if (mesh.part === 'Part3') {
        const side = mesh.id === 'ArtMesh14' ? 'L' : 'R';
        const knee = definitions['shin' + side].rest[1], ankle = definitions['foot' + side].rest[1];
        const shin = 1 - smooth((y - (knee - .045)) / .09);
        const foot = 1 - smooth((y - (ankle - .005)) / .045);
        return [['thigh' + side, 1 - shin], ['shin' + side, shin * (1 - foot)], ['foot' + side, shin * foot]];
      }
      if (!bodyParts.has(mesh.part)) return [['spine', 1]];
      let weights = torsoWeights(y);
      if ((mesh.id === 'ArtMesh12' || mesh.id === 'ArtMesh16') && (zone === 'L' || zone === 'R')) {
        const side = zone;
        const arm = 1 - smooth((y - .365) / .075);
        const lower = 1 - smooth((y - .145) / .08);
        weights = weights.map(([bone, weight]) => [bone, weight * (1 - arm)]);
        weights.push(['upper' + side, arm * (1 - lower)], ['fore' + side, arm * lower]);
      }
      if ((mesh.id === 'ArtMesh12' || mesh.id === 'ArtMesh15') && y < -.045) {
        const tail = smooth((-.045 - y) / .36) * .72;
        weights = weights.map(([bone, weight]) => [bone, weight * (1 - tail)]);
        weights.push(['tail', tail]);
      }
      return weights.filter(([, weight]) => weight > 1e-8);
    }

    runtime.resetParameters(); runtime.update(0);
    const geometries = drawables.ids.map((id, index) => {
      let dense = denseGeometry(drawables.vertexPositions[index], drawables.vertexUvs[index], drawables.indices[index], subdivide.has(id) ? 3 : 1);
      if (id === 'ArtMesh12' || id === 'ArtMesh16') dense = sleeveGeometry(dense);
      const registration = config.attachment_offsets?.[id];
      if (Array.isArray(registration) && registration.length === 2 && registration.every(Number.isFinite)) {
        for (let i = 0; i < dense.rest.length; i += 2) { dense.rest[i] += registration[0]; dense.rest[i + 1] += registration[1]; }
      }
      const mesh = {id, index, part: parts[drawables.parentPartIndices[index]], rest: dense.rest, uvs: dense.uvs, indices: dense.indices, positions: new Float32Array(dense.rest), weights: [], native: !bodyParts.has(parts[drawables.parentPartIndices[index]])};
      for (let i = 0; i < mesh.rest.length; i += 2) mesh.weights.push(weightsFor(mesh, mesh.rest[i], mesh.rest[i + 1], dense.zones?.[i / 2]));
      if (id === 'ArtMesh12' || id === 'ArtMesh16') {
        // Render the arms after their own torso triangles when they fold in front.
        // Shared positions/weights stay continuous across this draw-order split.
        const triangles = [];
        for (let i = 0; i < mesh.indices.length; i += 3) {
          const triangle = Array.from(mesh.indices.slice(i, i + 3));
          const arm = triangle.reduce((sum, vertex) => sum + mesh.weights[vertex].filter(([bone]) => bone.startsWith('upper') || bone.startsWith('fore')).reduce((total, [, weight]) => total + weight, 0), 0) / 3;
          triangles.push({triangle, arm});
        }
        triangles.sort((a, b) => a.arm - b.arm);
        mesh.indices = new Uint16Array(triangles.flatMap(item => item.triangle));
      }
      return mesh;
    });

    const accessors = {
      getDrawableVertices: mesh => mesh.positions,
      getDrawableVertexUvs: mesh => mesh.uvs,
      getDrawableVertexIndices: mesh => mesh.indices,
      getDrawableVertexCount: mesh => mesh.positions.length / 2,
      getDrawableVertexIndexCount: mesh => mesh.indices.length,
    };
    const originals = new Map();
    for (const [name, accessor] of Object.entries(accessors)) {
      const original = runtime.model[name];
      originals.set(name, {original, own: Object.hasOwn(runtime.model, name)});
      runtime.model[name] = function(index) { return geometries[index] ? accessor(geometries[index]) : original.call(this, index); };
    }

    function computeBones(pose) {
      for (const name of names) {
        const definition = definitions[name], parent = definition.parent;
        const [x, y] = definition.rest;
        let local;
        if (!parent) local = multiply(translate(x, y - (pose.crouch || 0)), rotate(radians(pose[name] || 0)));
        else {
          const rest = definitions[parent].rest;
          const lift = name === 'spine' ? pose.breath || 0 : 0;
          local = multiply(translate(x - rest[0], y - rest[1] + lift), rotate(radians(pose[name] || 0)));
        }
        world[name] = parent ? multiply(world[parent], local) : local;
        skin[name] = multiply(world[name], translate(-x, -y));
        joints[name] = [world[name][4], world[name][5]];
      }
      const pelvis = world.pelvis, pivot = [0, -.06];
      skin.tail = multiply(multiply(multiply(pelvis, translate(pivot[0] - definitions.pelvis.rest[0], pivot[1] - definitions.pelvis.rest[1])), rotate(radians(tailAngle))), translate(-pivot[0], -pivot[1]));
    }

    function plantedLegs(pose) {
      for (const side of ['L', 'R']) {
        const hip = joints['thigh' + side], target = definitions['foot' + side].rest;
        const upper = Math.hypot(definitions['shin' + side].rest[0] - definitions['thigh' + side].rest[0], definitions['shin' + side].rest[1] - definitions['thigh' + side].rest[1]);
        const lower = Math.hypot(target[0] - definitions['shin' + side].rest[0], target[1] - definitions['shin' + side].rest[1]);
        const dx = target[0] - hip[0], dy = target[1] - hip[1], length = clamp(Math.hypot(dx, dy), .0001, upper + lower);
        const offset = Math.acos(clamp((upper * upper + length * length - lower * lower) / (2 * upper * length), -1, 1));
        const angle = Math.atan2(dy, dx) + (side === 'L' ? -offset : offset);
        const knee = [hip[0] + Math.cos(angle) * upper, hip[1] + Math.sin(angle) * upper];
        const lowerAngle = Math.atan2(target[1] - knee[1], target[0] - knee[0]);
        pose['thigh' + side] = (angle + Math.PI / 2) * 180 / Math.PI;
        pose['shin' + side] = (lowerAngle - angle) * 180 / Math.PI;
        pose['foot' + side] = -(pose['thigh' + side] + pose['shin' + side]);
      }
    }

    function clipPose(clip, elapsed, reduced) {
      const pose = {};
      const peak = clip.peak || {}, settle = clip.settle || {};
      const keys = new Set([...names, ...Object.keys(peak), ...Object.keys(settle)]);
      let attack = 1, settling = 0;
      if (!reduced) {
        if (elapsed < .16) attack = -.12 * Math.sin(elapsed / .16 * Math.PI);
        else if (elapsed < .85) attack = smooth((elapsed - .16) / .69);
        settling = smooth((elapsed - 1.4) / 1.3);
      }
      for (const key of keys) pose[key] = mix((peak[key] || 0) * attack, settle[key] || 0, settling);
      if (!reduced && expression === 'happy') {
        const wave = smooth((elapsed - .8) / .15) * (1 - smooth((elapsed - 1.9) / .2));
        pose.handR = (pose.handR || 0) + Math.sin((elapsed - .8) * 14) * 14 * wave;
        pose.foreR = (pose.foreR || 0) + Math.sin((elapsed - .8) * 14) * 3 * wave;
      }
      return pose;
    }

    function applyGeometry() {
      for (const mesh of geometries) {
        const source = mesh.native ? runtime.nativePositions[mesh.index] : mesh.rest;
        for (let i = 0; i < mesh.positions.length; i += 2) {
          const x = source[i], y = source[i + 1];
          let px = 0, py = 0;
          for (const [name, weight] of mesh.weights[i / 2]) {
            const matrix = skin[name] || identity();
            px += (matrix[0] * x + matrix[2] * y + matrix[4]) * weight;
            py += (matrix[1] * x + matrix[3] * y + matrix[5]) * weight;
          }
          mesh.positions[i] = px; mesh.positions[i + 1] = py;
        }
      }
      const face = geometries.find(mesh => mesh.id === 'ArtMesh42');
      if (face) Object.assign(faceBounds, extent(face.positions));
      joints.head = [(faceBounds.left + faceBounds.right) / 2, (faceBounds.bottom + faceBounds.top) / 2];
      joints.neck = transform(skin.spine, 0, .45);
      for (const side of ['L', 'R']) {
        joints['shoulder' + side] = joints['upper' + side];
        joints['elbow' + side] = joints['fore' + side];
        joints['wrist' + side] = joints['hand' + side];
        joints['knee' + side] = joints['shin' + side];
      }
    }

    const rig = {
      bounds: runtime.bounds,
      viewBounds: {...(config.view_bounds || {left: -.45, right: .45, bottom: -.76, top: .79})},
      joints, faceBounds, geometries,
      step({expression: requested = 'neutral', elapsed = 0, dt = 1 / 30, state = 'idle', mouth = 0, reduced = false} = {}) {
        if (disposed) return;
        dt = clamp(Number.isFinite(dt) ? dt : 0, 0, .1);
        elapsed = Math.max(0, Number.isFinite(elapsed) ? elapsed : 0);
        time += dt;
        const next = Object.hasOwn(config.clips, requested) ? requested : 'neutral';
        if (next !== expression || elapsed + .05 < lastElapsed) {
          fromPose = {...livePose}; fromFace = new Float32Array(liveFace);
          expression = next; transition = 0;
        }
        lastElapsed = elapsed;
        transition = reduced ? 1 : clamp(transition + dt / .25, 0, 1);
        const blend = smooth(transition), clip = config.clips[expression];
        const target = clipPose(clip, elapsed, reduced);
        if (!reduced) target.breath = Math.sin(time * 1.6) * (state === 'speaking' ? .002 : .0012);
        const keys = new Set([...names, ...Object.keys(fromPose), ...Object.keys(target)]);
        livePose = {};
        for (const key of keys) livePose[key] = mix(fromPose[key] || 0, target[key] || 0, blend);
        const targetFace = new Float32Array(defaultFace);
        for (const [name, value] of Object.entries(clip.face || {})) {
          const index = parameterIndex.get(name);
          if (index !== undefined) targetFace[index] = value;
        }
        runtime.resetParameters();
        for (let i = 0; i < liveFace.length; i++) {
          liveFace[i] = mix(fromFace[i], targetFace[i], blend);
          runtime.setParameter(runtime.parameters.ids[i], liveFace[i]);
        }
        const phase = (time + 2.4) % 4.7;
        const blink = !reduced && phase < .16 ? Math.abs(phase - .08) / .08 : 1;
        for (const name of ['ParamEyeLOpen', 'ParamEyeROpen']) {
          const index = parameterIndex.get(name);
          if (index !== undefined) runtime.setParameter(name, liveFace[index] * blink);
        }
        const mouthIndex = parameterIndex.get('ParamMouthOpenY');
        runtime.setParameter('ParamMouthOpenY', Math.max(mouthIndex === undefined ? 0 : liveFace[mouthIndex], clamp(Number.isFinite(mouth) ? mouth : 0, 0, 1)));
        runtime.setParameter('ParamBreath', reduced ? .35 : (Math.sin(time * 1.6) + 1) * .4);
        runtime.update(dt);
        const tailTarget = -(livePose.spine || 0) * .45;
        if (reduced) { tailAngle = tailTarget; tailVelocity = 0; }
        else {
          tailVelocity += ((tailTarget - tailAngle) * 65 - tailVelocity * 12) * dt;
          tailAngle += tailVelocity * dt;
        }
        computeBones(livePose);
        plantedLegs(livePose);
        computeBones(livePose);
        applyGeometry();
      },
      hitTest(x, y) {
        if (disposed || !Number.isFinite(x) || !Number.isFinite(y)) return null;
        const hit = geometries.filter(mesh => drawables.opacities[mesh.index] > .05 && inside(mesh, x, y));
        if (!hit.length) return null;
        if (hit.some(mesh => mesh.part === 'Part6')) return 'hand';
        const height = faceBounds.top - faceBounds.bottom;
        if (hit.some(mesh => mesh.part === 'Part13') && y < faceBounds.bottom + height * .57 && y > faceBounds.bottom + height * .06) return 'cheek';
        if (y > faceBounds.bottom + height * .57 && hit.some(mesh => ['Part', 'Part13', 'Part15'].includes(mesh.part))) return 'head';
        for (const side of ['L', 'R']) if (Math.hypot(x - joints['upper' + side][0], y - joints['upper' + side][1]) < .065) return 'shoulder';
        const matrix = skin.spine, determinant = matrix[0] * matrix[3] - matrix[1] * matrix[2];
        const px = x - matrix[4], py = y - matrix[5];
        const rx = (matrix[3] * px - matrix[2] * py) / determinant, ry = (-matrix[1] * px + matrix[0] * py) / determinant;
        if (Math.abs(rx) < .125 && ry > .19 && ry < .425) return 'chest';
        return null;
      },
      dispose() {
        if (disposed) return;
        disposed = true;
        for (const [name, entry] of originals) {
          if (entry.own) runtime.model[name] = entry.original;
          else delete runtime.model[name];
        }
      },
    };
    rig.step({reduced: true, dt: 0});
    return rig;
  }

  window.AmadeusFullbodyRig = Object.freeze({create});
})();
