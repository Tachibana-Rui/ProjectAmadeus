/* Local Cubism 5 adapter. Framework/Core licenses: /vendor/cubism5-*-LICENSE.md. */
'use strict';
(() => {
  let started = false, activeModels = 0;
  const contextReferences = new WeakMap();
  const MiB = 1024 * 1024;
  const LIMITS = Object.freeze({descriptor: MiB, moc: 64 * MiB, texture: 128 * MiB,
    physics: 4 * MiB, pose: MiB, userdata: 4 * MiB, motion: 16 * MiB, expression: MiB, sound: 32 * MiB});
  function fail(code, detail) { return new Error(`${code}${detail ? ': ' + detail : ''}`); }
  function framework() {
    const sdk = window.AmadeusCubismFramework;
    if (!window.Live2DCubismCore || !sdk) throw fail('avatar_runtime_unavailable');
    if (!started) {
      const option = new sdk.Option(); option.loggingLevel = sdk.LogLevel.LogLevel_Off;
      sdk.CubismFramework.startUp(option); sdk.CubismFramework.initialize(); started = true;
    }
    return sdk;
  }
  function renderingMode(settings) {
    const mode=settings?.rendering?.antialias||'standard';
    if(!['off','standard','high'].includes(mode))throw fail('avatar_antialias_invalid');
    return mode;
  }
  function renderingDiagnostics(gl,mode,warnings=[]) {
    const framebuffer=gl.getParameter(gl.FRAMEBUFFER_BINDING);gl.bindFramebuffer(gl.FRAMEBUFFER,null);
    const attributes=gl.getContextAttributes(),samples=gl.getParameter(gl.SAMPLES),sampleBuffers=gl.getParameter(gl.SAMPLE_BUFFERS);
    gl.bindFramebuffer(gl.FRAMEBUFFER,framebuffer);
    const antialiasRequested=mode!=='off',contextAntialias=attributes?.antialias===true,msaaActive=contextAntialias&&samples>0;
    if(antialiasRequested&&!msaaActive)warnings.push(`浏览器未启用硬件多重采样（antialias=${contextAntialias}, samples=${samples}）；仍可使用纹理 mipmap 和高档超采样。`);
    if(!antialiasRequested&&contextAntialias)warnings.push('当前画布沿用了已开启抗锯齿的 WebGL context；关闭抗锯齿需重建画布。');
    return {mode,antialiasRequested,requestedAntialias:antialiasRequested,contextAntialias,antialias:contextAntialias,samples,sampleBuffers,msaaActive,mipmapsRequested:antialiasRequested,
      textureFiltering:'pending',baseTextureBytes:0,mipmapBytes:0,gpuTextureBytes:0,canvasWidth:gl.canvas.width,canvasHeight:gl.canvas.height};
  }
  async function bounded(url, maximum, signal, fetchAsset = fetch) {
    const response = await fetchAsset(url, {credentials: 'same-origin', redirect: 'error', signal});
    if (!response.ok) throw fail('avatar_asset_unavailable', `${response.status} ${new URL(url, location.href).pathname}`);
    if (Number(response.headers.get('content-length')) > maximum) throw fail('avatar_asset_too_large', `${maximum / MiB} MiB limit`);
    const reader = response.body?.getReader();
    if (!reader) throw fail('avatar_asset_unavailable', 'empty response');
    const chunks = []; let total = 0;
    try {
      while (true) {
        const {value, done} = await reader.read(); if (done) break;
        total += value.byteLength;
        if (total > maximum) throw fail('avatar_asset_too_large', `${maximum / MiB} MiB limit`);
        chunks.push(value);
      }
    } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
    const output = new Uint8Array(total); let offset = 0;
    for (const chunk of chunks) { output.set(chunk, offset); offset += chunk.byteLength; }
    return output.buffer;
  }
  function assetUrl(base, relative) {
    if (typeof relative !== 'string' || !relative || relative.length > 4096 || relative.includes('\\')) throw fail('avatar_descriptor_invalid', 'resource path');
    // Catalog URLs are already encoded; descriptor File values are literal
    // author filenames, where %, # and spaces must not become URL syntax.
    const encoded = relative.startsWith('/') || /^https?:\/\//.test(relative)
      ? relative : relative.split('/').map(part=>encodeURIComponent(part)).join('/');
    const resolved = new URL(encoded, base);
    const root = base.pathname.match(/^\/api\/live2d\/models\/[^/]+\/assets\//)?.[0] || base.pathname;
    if (resolved.origin !== location.origin || !resolved.pathname.startsWith(root) || resolved.search || resolved.hash) throw fail('avatar_descriptor_invalid', 'resource outside model');
    return resolved.href;
  }
  const identity = () => new Float32Array([1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1]);
  function validateMotion(json) {
    const meta=json.Meta;
    if(!meta||!Number.isFinite(meta.Duration)||meta.Duration<0||!Number.isFinite(meta.Fps)||meta.Fps<=0
      ||!Array.isArray(json.Curves)||json.Curves.length>10000||meta.CurveCount!==json.Curves.length)return false;
    let segments=0,points=0;
    for(const curve of json.Curves) {
      if(!['Parameter','PartOpacity','Model'].includes(curve.Target)||typeof curve.Id!=='string'||!Array.isArray(curve.Segments)||curve.Segments.length<2||!curve.Segments.every(Number.isFinite))return false;
      points++;let i=2;
      while(i<curve.Segments.length){const type=curve.Segments[i];if(![0,1,2,3].includes(type))return false;i+=type===1?7:3;segments++;points+=type===1?3:1;}
      if(i!==curve.Segments.length||segments>1000000||points>3000000)return false;
    }
    return meta.TotalSegmentCount===segments&&meta.TotalPointCount===points;
  }
  function physicsController(user,model,json,binding,diagnostics) {
    const parameters=model.getModel().parameters,indexById=new Map(parameters.ids.map((id,index)=>[id,index]));
    const settings=json?.PhysicsSettings||[];
    const unique=values=>[...new Set(values.filter(id=>typeof id==='string'))];
    const inputs=unique(settings.flatMap(setting=>(setting.Input||[]).map(input=>input.Source?.Id)));
    const outputs=unique(settings.flatMap(setting=>(setting.Output||[]).map(output=>output.Destination?.Id)));
    const matchedInputs=inputs.filter(id=>indexById.has(id)),matchedOutputs=outputs.filter(id=>indexById.has(id));
    const inputIndices=matchedInputs.map(id=>indexById.get(id)),outputIndices=matchedOutputs.map(id=>indexById.get(id));
    const previousInputs=new Float32Array(inputIndices.map(index=>parameters.values[index]));
    const previousOutputs=new Float32Array(outputIndices.map(index=>parameters.values[index]));
    const matched=inputs.length===matchedInputs.length&&outputs.length===matchedOutputs.length;
    let enabled=!!user._physics&&matched;
    const beforeOutputs=new Float32Array(outputIndices.length);
    const status=diagnostics.physics={file:binding?.file||null,source:binding?.source||'unavailable',
      status:user._physics?'loaded':binding?.status||'unavailable',state:user._physics?'ready':'unavailable',
      settings:settings.length,inputs,outputs,matched_inputs:matchedInputs,matched_outputs:matchedOutputs,
      unmatched_inputs:inputs.filter(id=>!indexById.has(id)),unmatched_outputs:outputs.filter(id=>!indexById.has(id)),
      enabled,stabilized:false,evaluations:0,input_delta:0,output_delta:0,applied_output_delta:0,
      peak_input_delta:0,peak_output_delta:0,changed_outputs:[],errors:binding?.errors||[]};
    if(!matched){status.state='unmatched_parameters';diagnostics.warnings.push(`物理参数未全部匹配，已暂停该物理文件：${status.unmatched_inputs.length} 个输入、${status.unmatched_outputs.length} 个输出。`);}
    function stabilize(){
      if(!user._physics||!matched)return;
      user._physics.stabilization(model);status.stabilized=true;
      for(let i=0;i<inputIndices.length;i++)previousInputs[i]=parameters.values[inputIndices[i]];
      for(let i=0;i<outputIndices.length;i++)previousOutputs[i]=parameters.values[outputIndices[i]];
    }
    stabilize();
    return {
      setEnabled(value){enabled=value!==false&&matched;status.enabled=enabled&&!!user._physics;if(status.enabled){stabilize();status.state='ready';}else if(user._physics)status.state=matched?'disabled':'unmatched_parameters';},
      evaluate(dt){
        if(!enabled||!user._physics||dt<=0)return;
        let inputDelta=0;
        for(let i=0;i<inputIndices.length;i++){const value=parameters.values[inputIndices[i]];inputDelta=Math.max(inputDelta,Math.abs(value-previousInputs[i]));previousInputs[i]=value;}
        for(let i=0;i<outputIndices.length;i++)beforeOutputs[i]=parameters.values[outputIndices[i]];
        user._physics.evaluate(model,dt);status.evaluations++;
        let outputDelta=0,appliedDelta=0;const changed=[];
        for(let i=0;i<outputIndices.length;i++){
          const value=parameters.values[outputIndices[i]],delta=Math.abs(value-previousOutputs[i]);
          if(!Number.isFinite(value))throw fail('avatar_physics_invalid',`non-finite output ${matchedOutputs[i]}`);
          outputDelta=Math.max(outputDelta,delta);appliedDelta=Math.max(appliedDelta,Math.abs(value-beforeOutputs[i]));
          if(delta>1e-5)changed.push(matchedOutputs[i]);previousOutputs[i]=value;
        }
        Object.assign(status,{input_delta:inputDelta,output_delta:outputDelta,applied_output_delta:appliedDelta,changed_outputs:changed,
          peak_input_delta:Math.max(status.peak_input_delta,inputDelta),peak_output_delta:Math.max(status.peak_output_delta,outputDelta),
          state:!matchedOutputs.length?'no_matching_outputs':inputDelta>1e-5||outputDelta>1e-5?'responding':'settled'});
      }
    };
  }
  function idleController(sdk,parameters,writeParameter,diagnostics,occupied=()=>new Set(),hints=[]) {
    if(!sdk?.CubismBreath||!sdk?.BreathParameterData)throw fail('avatar_runtime_unavailable','CubismBreath');
    const indices=new Map(parameters.ids.map((id,index)=>[id,index]));
    // Live2D's sample breath component also drives small head/body movements.
    // Only documented standard IDs are selected; CDI labels never grant access
    // to arbitrary outfit, accessory or custom physics-source parameters.
    const standards=[
      ['ParamAngleX','PARAM_ANGLE_X','sway',15,6.5345,.5],
      ['ParamAngleY','PARAM_ANGLE_Y','sway',8,3.5345,.5],
      ['ParamAngleZ','PARAM_ANGLE_Z','sway',10,5.5345,.5],
      ['ParamBodyAngleX','PARAM_BODY_ANGLE_X','sway',4,15.5345,.5],
      ['ParamBreath','PARAM_BREATH','breath',.5,3.2345,1]
    ];
    const candidates=standards.flatMap(([modern,legacy,kind,peak,cycle,weight])=>{
      const id=indices.has(modern)?modern:indices.has(legacy)?legacy:null;if(!id)return[];
      const index=indices.get(id),minimum=parameters.minimumValues[index],maximum=parameters.maximumValues[index],baseline=parameters.defaultValues[index];
      if(!(maximum>minimum)||![minimum,maximum,baseline].every(Number.isFinite))return[];
      return[{id,kind,peak:kind==='breath'?(maximum-minimum)/2:Math.min(peak,(maximum-minimum)/2),
        offset:kind==='breath'?(minimum+maximum)/2-baseline:0,cycle,weight,index}];
    });
    const breath=sdk.CubismBreath.create();let config={},active=true,disposed=false;
    const status=diagnostics.idle={implementation:'CubismBreath',enabled:true,active:true,state:'ready',
      available_parameters:candidates.map(entry=>entry.id),parameters:[],active_parameters:[],blocked_parameters:[],updates:0,peak_delta:0,
      custom_physics_inputs:(diagnostics.physics?.inputs||[]).filter(id=>!candidates.some(candidate=>candidate.id===id))
        .map(id=>({id,name:hints.find(hint=>hint.id===id)?.name||null}))};
    function configure(value={}){
      config={enabled:true,breath:true,sway:true,strength:1,prefer_native:true,...value};
      config.strength=Math.max(0,Math.min(2,Number.isFinite(config.strength)?config.strength:1));
      const vector=new sdk.csmVector();status.parameters=[];
      for(const entry of candidates)if(config[entry.kind]!==false){
        vector.pushBack(new sdk.BreathParameterData(entry.id,entry.offset,entry.peak,entry.cycle,entry.weight*config.strength));status.parameters.push(entry.id);
      }
      breath.setParameters(vector);status.enabled=config.enabled!==false;status.strength=config.strength;
      status.state=!status.enabled?'disabled':status.parameters.length?'ready':'no_matching_parameters';
      status.active_parameters=[];status.blocked_parameters=[];
    }
    configure();
    return {
      configure,
      setActive(value){active=value!==false;status.active=active;if(!active){status.state='native_idle';status.active_parameters=[];}},
      update(dt){
        if(disposed||dt<=0)return;
        if(!status.enabled||!active||!config.strength||!status.parameters.length){status.state=!status.enabled?'disabled':!active?'native_idle':!config.strength?'zero_strength':'no_matching_parameters';return;}
        const blocked=occupied(),used=[],skipped=[];let delta=0;
        breath.updateParameters({addParameterValueById(id,value,weight){
          if(blocked.has(id)){skipped.push(id);return;}
          const index=indices.get(id),before=parameters.values[index];
          writeParameter(id,before+value*weight);delta=Math.max(delta,Math.abs(parameters.values[index]-before));used.push(id);
        }},dt);
        status.updates++;status.active_parameters=used;status.blocked_parameters=skipped;status.peak_delta=Math.max(status.peak_delta,delta);
        status.state=used.length?'running':'parameter_conflict';
      },
      dispose(){if(disposed)return;disposed=true;sdk.CubismBreath.delete(breath);status.state='disposed';status.active_parameters=[];}
    };
  }
  function multiply(a,b) {
    const out = new Float32Array(16);
    for(let c=0;c<4;c++)for(let r=0;r<4;r++)for(let k=0;k<4;k++)out[c*4+r]+=a[k*4+r]*b[c*4+k];
    return out;
  }
  function measure(drawables, matrix = identity(), canvasInfo) {
    const bounds = {left:Infinity,right:-Infinity,bottom:Infinity,top:-Infinity};
    for(let drawable=0;drawable<drawables.vertexPositions.length;drawable++) {
      // Exported models often keep hidden outfit/background meshes far outside
      // the neutral figure. They must not shrink the initial camera to a dot.
      if(drawables.opacities && drawables.opacities[drawable]<=.001)continue;
      const points=drawables.vertexPositions[drawable];for(let i=0;i+1<points.length;i+=2) {
      const x=points[i]*matrix[0]+points[i+1]*matrix[4]+matrix[12], y=points[i]*matrix[1]+points[i+1]*matrix[5]+matrix[13];
      if(!Number.isFinite(x)||!Number.isFinite(y))continue;
      bounds.left=Math.min(bounds.left,x);bounds.right=Math.max(bounds.right,x);bounds.bottom=Math.min(bounds.bottom,y);bounds.top=Math.max(bounds.top,y);
      }
    }
    if(canvasInfo) {
      const unit=canvasInfo.PixelsPerUnit;
      const left=-canvasInfo.CanvasOriginX/unit,right=(canvasInfo.CanvasWidth-canvasInfo.CanvasOriginX)/unit;
      const bottom=-canvasInfo.CanvasOriginY/unit,top=(canvasInfo.CanvasHeight-canvasInfo.CanvasOriginY)/unit;
      const a={x:left*matrix[0]+matrix[12],y:bottom*matrix[5]+matrix[13]},b={x:right*matrix[0]+matrix[12],y:top*matrix[5]+matrix[13]};
      // Some exports contain very large off-canvas masking/effect meshes with
      // nonzero opacity. Honour the author's canvas for those outliers while
      // retaining normal hair/clothing margins for other models.
      if(bounds.right-bounds.left>Math.abs(b.x-a.x)*1.5){bounds.needsVisibleFit=true;bounds.left=Math.max(bounds.left,Math.min(a.x,b.x));bounds.right=Math.min(bounds.right,Math.max(a.x,b.x));}
      if(bounds.top-bounds.bottom>Math.abs(b.y-a.y)*1.5){bounds.needsVisibleFit=true;bounds.bottom=Math.max(bounds.bottom,Math.min(a.y,b.y));bounds.top=Math.min(bounds.top,Math.max(a.y,b.y));}
    }
    if(!(bounds.right>bounds.left&&bounds.top>bounds.bottom))throw fail('avatar_model_invalid','empty geometry');
    return Object.freeze(bounds);
  }
  function visibleBounds(canvas,gl,renderer,sdk,bounds,layoutMatrix) {
    if(!bounds.needsVisibleFit)return bounds;
    const width=canvas.width,height=canvas.height,size=512;
    try {
      canvas.width=size;canvas.height=size;
      const scale=Math.min(size/(bounds.right-bounds.left),size/(bounds.top-bounds.bottom))*.96;
      const sx=2*scale/size,sy=sx,tx=-(bounds.left+bounds.right)*sx/2,ty=-(bounds.top+bounds.bottom)*sy/2;
      const camera=identity();camera[0]=sx;camera[5]=sy;camera[12]=tx;camera[13]=ty;
      const matrix=new sdk.CubismMatrix44();matrix.setMatrix(multiply(camera,layoutMatrix));
      gl.viewport(0,0,size,size);gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);
      renderer.setMvpMatrix(matrix);renderer.setRenderState(null,[0,0,size,size]);renderer.drawModel();
      const pixels=new Uint8Array(size*size*4);gl.readPixels(0,0,size,size,gl.RGBA,gl.UNSIGNED_BYTE,pixels);
      let left=size,right=-1,bottom=size,top=-1;
      for(let y=0;y<size;y++)for(let x=0;x<size;x++)if(pixels[(y*size+x)*4+3]>4){left=Math.min(left,x);right=Math.max(right,x);bottom=Math.min(bottom,y);top=Math.max(top,y);}
      if(right<left||top<bottom)return bounds;
      // One pixel of outward padding includes antialiased edge coverage. This
      // probe changes the camera only, never meshes, parts or author defaults.
      return Object.freeze({left:((left-1)*2/size-1-tx)/sx,right:((right+2)*2/size-1-tx)/sx,
        bottom:((bottom-1)*2/size-1-ty)/sy,top:((top+2)*2/size-1-ty)/sy});
    }finally{canvas.width=width;canvas.height=height;}
  }
  // Decode sequentially. POT texture mipmaps reduce alpha-edge shimmer while
  // minifying a moving model. WebGL 1 NPOT textures retain legal LINEAR sampling.
  async function texture(gl, bytes, signal, budget, imageOrientation = 'none',options={}) {
    let bitmap;
    try { bitmap=await createImageBitmap(new Blob([bytes]),{premultiplyAlpha:'premultiply',colorSpaceConversion:'none',imageOrientation}); }
    catch { throw fail('avatar_texture_invalid','image decoding failed'); }
    let output;
    try {
      signal?.throwIfAborted(); const max=gl.getParameter(gl.MAX_TEXTURE_SIZE);
      if(bitmap.width>max||bitmap.height>max)throw fail('avatar_texture_too_large',`${bitmap.width}×${bitmap.height}; GPU MAX_TEXTURE_SIZE=${max}`);
      const decoded=bitmap.width*bitmap.height*4,mode=options.antialias||'standard';
      if(budget.used+decoded>budget.maximum)throw fail('avatar_gpu_budget_exceeded',`${Math.ceil((budget.used+decoded)/MiB)} MiB textures; budget ${budget.maximum/MiB} MiB. Use a smaller model or a device with more memory.`);
      const pot=(bitmap.width&(bitmap.width-1))===0&&(bitmap.height&(bitmap.height-1))===0;
      let mipmapBytes=0,width=bitmap.width,height=bitmap.height,mipmaps=false,downgradeReason=null;
      while(width>1||height>1){width=Math.max(1,width>>1);height=Math.max(1,height>>1);mipmapBytes+=width*height*4;}
      const remainingBase=budget.remainingBaseBytes===undefined?decoded*Math.max(0,(budget.remainingTextures||1)-1):Math.max(0,budget.remainingBaseBytes-decoded);
      function uploadBase(){
        output=gl.createTexture();if(!output)throw fail('avatar_texture_unavailable');gl.bindTexture(gl.TEXTURE_2D,output);
        gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
        gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,bitmap);
        const error=gl.getError();if(error!==gl.NO_ERROR)throw fail(error===gl.OUT_OF_MEMORY?'avatar_gpu_out_of_memory':'avatar_texture_upload_failed',`WebGL ${error}`);
      }
      uploadBase();
      if(mode!=='off') {
        if(!pot)downgradeReason='NPOT 纹理在 WebGL 1 使用 LINEAR，未生成 mipmap。';
        else if(budget.used+decoded+mipmapBytes+remainingBase>budget.maximum)downgradeReason='纹理 mipmap 超出显存预算，已保留基础贴图并降为 LINEAR。';
        else {
          gl.generateMipmap(gl.TEXTURE_2D);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR_MIPMAP_LINEAR);
          const error=gl.getError();
          if(error===gl.NO_ERROR)mipmaps=true;
          else {
            // Delete a partially allocated chain before retrying only level 0.
            gl.deleteTexture(output);output=null;signal?.throwIfAborted();
            if(gl.isContextLost())throw fail('avatar_webgl_context_lost');
            uploadBase();downgradeReason=`mipmap 分配失败（WebGL ${error}），已释放并降为 LINEAR。`;
          }
        }
      }
      if(!mipmaps)mipmapBytes=0;
      budget.used+=decoded+mipmapBytes;
      if(budget.remainingBaseBytes!==undefined)budget.remainingBaseBytes=remainingBase;
      if(budget.remainingTextures!==undefined)budget.remainingTextures=Math.max(0,budget.remainingTextures-1);
      if(downgradeReason)options.warnings?.push(`${options.file||'贴图'}：${downgradeReason}`);
      return {texture:output,width:bitmap.width,height:bitmap.height,bytes:decoded+mipmapBytes,baseBytes:decoded,mipmapBytes,mipmaps,mipmapped:mipmaps,
        filter:mipmaps?'LINEAR_MIPMAP_LINEAR':'LINEAR',downgradeReason};
    } catch(error) { if(output)gl.deleteTexture(output);throw error; }
    finally { gl.bindTexture(gl.TEXTURE_2D,null);bitmap.close(); }
  }
  function animations(sdk,user,model,descriptor,modelSetting,base,signal,fetchAsset,catalog,diagnostics) {
    const manager=new sdk.CubismMotionManager(), expressionsManager=new sdk.CubismExpressionMotionManager();
    manager.setEventCallback(()=>{});
    const controller=new AbortController(), abort=()=>controller.abort();
    signal?.addEventListener('abort',abort,{once:true});if(signal?.aborted)abort();
    const motions=new Map(), expressions=new Map(), pending=new Map(), metadata=new WeakMap();
    const groups=new Map(Object.entries(descriptor.FileReferences.Motions||{}).filter(([,entries])=>Array.isArray(entries)).map(([name,entries])=>[name,entries.map(e=>({...e}))]));
    const expressionFiles=new Map((descriptor.FileReferences.Expressions||[]).map(e=>[e.Name,{...e}]));
    for(const entry of catalog?.motions||[]) {
      const group=entry.group||'Imported', index=Number.isInteger(entry.index)?entry.index:(groups.get(group)?.length||0);
      if(!groups.has(group))groups.set(group,[]);
      groups.get(group)[index]={...groups.get(group)[index],...entry,File:entry.file||entry.File,Sound:entry.sound||entry.Sound};
    }
    for(const entry of catalog?.expressions||[])expressionFiles.set(entry.name||entry.Name||entry.id,{...entry,File:entry.file||entry.File});
    const effectIds=name=>{
      const ids=new sdk.csmVector();
      for(const group of descriptor.Groups||[])if(group.Name===name&&Array.isArray(group.Ids))for(const id of group.Ids)ids.pushBack(sdk.CubismFramework.getIdManager().getId(id));
      return ids;
    };
    const eyeBlinkIds=effectIds('EyeBlink'), lipSyncIds=effectIds('LipSync');
    let disposed=false,motionRequest=0,expressionRequest=0,activeParameters=new Set(),activeExpressionParameters=new Set(),audio=null,audioUrl=null,soundMuted=false;
    function stopSound(){if(audio){audio.pause();audio.src='';audio=null;}if(audioUrl){URL.revokeObjectURL(audioUrl);audioUrl=null;}}
    async function get(kind,key,entry) {
      if(disposed)throw fail('avatar_disposed');if(!entry?.File)return null;
      const cache=kind==='motion'?motions:expressions;if(cache.has(key))return cache.get(key);
      const pendingKey=`${kind}:${key}`;
      if(!pending.has(pendingKey))pending.set(pendingKey,(async()=>{
        const bytes=await bounded(assetUrl(base,entry.url||entry.File),LIMITS[kind],controller.signal,fetchAsset);
        const json=JSON.parse(new TextDecoder().decode(bytes));
        if(kind==='motion'&&!validateMotion(json))throw fail('avatar_animation_invalid','expected motion3.json curves and finite metadata');
        if(kind==='expression'&&(!Array.isArray(json.Parameters)||json.Type!=='Live2D Expression'
          ||json.Parameters.some(parameter=>typeof parameter.Id!=='string'||!Number.isFinite(parameter.Value))))throw fail('avatar_animation_invalid','expected exp3.json parameters');
        if(disposed)throw fail('avatar_disposed');
        const clip=kind==='motion'?user.loadMotion(bytes,bytes.byteLength,key,()=>{},()=>{}):user.loadExpression(bytes,bytes.byteLength,key);
        if(!clip)throw fail('avatar_animation_invalid',entry.File);
        if(kind==='motion') {
          const motionJson=new sdk.CubismMotionJson(bytes,bytes.byteLength);
          let loop;try{loop=motionJson.isMotionLoop();}finally{motionJson.release();}
          const parameters=(json.Curves||[]).filter(c=>c.Target==='Parameter').map(c=>c.Id);
          const known=new Set(model.getModel().parameters.ids);
          diagnostics.animations[key]={file:entry.File,parameters:parameters.filter(id=>known.has(id)),unmatched:parameters.filter(id=>!known.has(id)),
            parts:(json.Curves||[]).filter(c=>c.Target==='PartOpacity').map(c=>c.Id),model:(json.Curves||[]).filter(c=>c.Target==='Model').map(c=>c.Id)};
          metadata.set(clip,{loop,parameters:new Set(parameters),effects:(json.Curves||[]).filter(c=>c.Target==='Model').map(c=>c.Id),fadeIn:clip.getFadeInTime(),fadeOut:clip.getFadeOutTime()});
          clip.setEffectIds(eyeBlinkIds,lipSyncIds);
        }else metadata.set(clip,{parameters:new Set(json.Parameters.map(parameter=>parameter.Id)),fadeIn:clip.getFadeInTime(),fadeOut:clip.getFadeOutTime()});
        cache.set(key,clip);return clip;
      })());
      try{return await pending.get(pendingKey);}finally{pending.delete(pendingKey);}
    }
    const motionEntry=(group,index)=>Number.isInteger(index)&&index>=0?groups.get(group)?.[index]:null;
    return {
      motionGroups:Object.freeze(Object.fromEntries([...groups].map(([name,entries])=>[name,entries.length]))),
      expressionNames:Object.freeze([...expressionFiles.keys()]),
      get activeMotionParameters(){return activeParameters;},
      get activeExpressionParameters(){return activeExpressionParameters;},
      configureEffects(eyes,lips){
        eyeBlinkIds.clear();lipSyncIds.clear();
        for(const id of eyes)eyeBlinkIds.pushBack(sdk.CubismFramework.getIdManager().getId(id));
        for(const id of lips)lipSyncIds.pushBack(sdk.CubismFramework.getIdManager().getId(id));
        for(const clip of motions.values())clip.setEffectIds(eyeBlinkIds,lipSyncIds);
      },
      loadMotion:async(group,index=0)=>!!await get('motion',JSON.stringify([group,index]),motionEntry(group,index)),
      loadExpression:async name=>!!await get('expression',name,expressionFiles.get(name)),
      async playMotion(group,index=0,{priority=2,force=true,loop,fadeIn,fadeOut,sound=false}={}) {
        if(!Number.isInteger(priority)||priority<1||priority>3)throw fail('avatar_motion_priority_invalid');
        if(loop!==undefined&&typeof loop!=='boolean')throw fail('avatar_motion_loop_invalid');
        const request=++motionRequest,entry=motionEntry(group,index),clip=await get('motion',JSON.stringify([group,index]),entry);
        if(!clip||disposed||request!==motionRequest)return false;
        if(force)manager.setReservePriority(priority);else if(!manager.reserveMotion(priority))return false;
        const meta=metadata.get(clip);clip.setLoop(loop===undefined?meta.loop:loop);
        clip.setFadeInTime(Number.isFinite(fadeIn)&&fadeIn>=0?fadeIn:(entry.FadeInTime??meta.fadeIn));
        clip.setFadeOutTime(Number.isFinite(fadeOut)&&fadeOut>=0?fadeOut:(entry.FadeOutTime??meta.fadeOut));
        stopSound();const begun=manager.startMotionPriority(clip,false,priority)!==-1;
        if(begun){
          const effectParameters=[];
          for(const [effect,ids]of[['EyeBlink',eyeBlinkIds],['LipSync',lipSyncIds]])if(meta.effects.includes(effect))for(let i=0;i<ids.getSize();i++)effectParameters.push(ids.at(i).getString().s);
          activeParameters=new Set([...activeParameters,...meta.parameters,...effectParameters]);
          diagnostics.animations[JSON.stringify([group,index])].options={loop:loop===undefined?meta.loop:loop,fadeIn:clip.getFadeInTime(),fadeOut:clip.getFadeOutTime(),priority};
        }
        if(begun&&sound&&!soundMuted&&entry.Sound) {
          try {
            const bytes=await bounded(assetUrl(base,entry.Sound),LIMITS.sound,controller.signal,fetchAsset);
            if(disposed||soundMuted||request!==motionRequest)return begun;
            audioUrl=URL.createObjectURL(new Blob([bytes]));audio=new Audio(audioUrl);audio.volume=.5;
            audio.addEventListener('ended',stopSound,{once:true});await audio.play();
          }catch(error){stopSound();diagnostics.soundError=error.message;}
        }
        return begun;
      },
      async playExpression(name,{fadeIn,fadeOut}={}) {
        const request=++expressionRequest,clip=await get('expression',name,expressionFiles.get(name));
        if(!clip||disposed||request!==expressionRequest)return false;
        const meta=metadata.get(clip);clip.setFadeInTime(Number.isFinite(fadeIn)&&fadeIn>=0?fadeIn:meta.fadeIn);clip.setFadeOutTime(Number.isFinite(fadeOut)&&fadeOut>=0?fadeOut:meta.fadeOut);
        const begun=expressionsManager.startMotion(clip,false)!==-1;
        if(begun)activeExpressionParameters=new Set([...activeExpressionParameters,...meta.parameters]);
        return begun;
      },
      stopMotions(){if(disposed)return;++motionRequest;manager.stopAllMotions();manager.setReservePriority(0);activeParameters=new Set();stopSound();},
      clearExpression(){if(disposed)return;++expressionRequest;expressionsManager.stopAllMotions();activeExpressionParameters=new Set();},stopSound,
      setSoundMuted(value){soundMuted=!!value;if(audio)audio.muted=soundMuted;},
      isMotionPlaying:()=>!disposed&&!manager.isFinished(),
      update(dt){if(disposed)return;manager.updateMotion(model,dt);if(manager.isFinished())activeParameters=new Set();expressionsManager.updateMotion(model,dt);if(expressionsManager.isFinished())activeExpressionParameters=new Set();},
      dispose(){if(disposed)return;disposed=true;controller.abort();signal?.removeEventListener('abort',abort);stopSound();manager.stopAllMotions();expressionsManager.stopAllMotions();manager.release();expressionsManager.release();
        for(const clip of [...motions.values(),...expressions.values()])clip.release();motions.clear();expressions.clear();pending.clear();eyeBlinkIds.clear();lipSyncIds.clear();}
    };
  }
  async function load({canvas,modelUrl='/assets/kurisu-full/kurisu.model3.json',signal,fetchAsset=fetch,catalog,settings={}}={}) {
    if(!(canvas instanceof HTMLCanvasElement))throw fail('avatar_canvas_invalid');
    const sdk=framework(),descriptorUrl=new URL(modelUrl,location.href);
    if(descriptorUrl.origin!==location.origin||!/^\/(assets\/|api\/live2d\/models\/[^/]+\/assets\/)/.test(descriptorUrl.pathname))throw fail('avatar_descriptor_invalid');
    const base=new URL('.',descriptorUrl),descriptorBytes=await bounded(descriptorUrl.href,LIMITS.descriptor,signal,fetchAsset);
    const descriptor=JSON.parse(new TextDecoder().decode(descriptorBytes)),files=descriptor.FileReferences;
    if(descriptor.Version!==3||!files||!Array.isArray(files.Textures)||!files.Textures.length||files.Textures.length>32)throw fail('avatar_descriptor_invalid','expected model3 with 1–32 textures');
    const antialias=renderingMode(settings);
    const gl=canvas.getContext('webgl',{alpha:true,premultipliedAlpha:true,antialias:antialias!=='off',preserveDrawingBuffer:false});
    if(!gl)throw fail('avatar_webgl_unavailable');
    const user=new sdk.CubismUserModel(),textures=[],budget={used:0,maximum:(navigator.deviceMemory&&navigator.deviceMemory<=2?256:768)*MiB,remainingTextures:files.Textures.length};
    const textureHints=catalog?.capabilities?.textures;
    if(textureHints?.length===files.Textures.length&&textureHints.every(texture=>texture.width>0&&texture.height>0))budget.remainingBaseBytes=textureHints.reduce((total,texture)=>total+texture.width*texture.height*4,0);
    let player,modelSetting,eyeBlink,physics,idle,disposed=false,counted=false;
    const diagnostics={sdk:'Cubism Web Framework 5-r.3',maxTextureSize:gl.getParameter(gl.MAX_TEXTURE_SIZE),textureBudgetBytes:budget.maximum,textures:[],animations:{},warnings:[]};
    diagnostics.rendering=renderingDiagnostics(gl,antialias,diagnostics.warnings);
    try {
      const mocBytes=await bounded(assetUrl(base,files.Moc),LIMITS.moc,signal,fetchAsset);
      signal?.throwIfAborted();
      const bytesHeader=new Uint8Array(mocBytes,0,Math.min(8,mocBytes.byteLength));
      if(bytesHeader.length<8||String.fromCharCode(...bytesHeader.slice(0,4))!=='MOC3')throw fail('avatar_model_invalid','expected MOC3');
      diagnostics.mocVersion=bytesHeader[4];diagnostics.latestMocVersion=Live2DCubismCore.Version.csmGetLatestMocVersion();
      if(diagnostics.mocVersion>diagnostics.latestMocVersion)throw fail('avatar_moc_version_unsupported',`MOC ${diagnostics.mocVersion}, Core supports ${diagnostics.latestMocVersion}`);
      user.loadModel(mocBytes,true);const model=user.getModel();if(!model)throw fail('avatar_model_invalid','MOC3 consistency or Core allocation failed');
      const catalogPhysics=catalog?.physics;
      const physicsBinding=catalogPhysics||{file:files.Physics||null,source:files.Physics?'declared':'unavailable',status:files.Physics?'bound':'unavailable',errors:[]};
      let physicsJson=null;
      if(physicsBinding.status==='bound'&&physicsBinding.file) {
        const bytes=await bounded(assetUrl(base,physicsBinding.url||physicsBinding.file),LIMITS.physics,signal,fetchAsset);
        physicsJson=JSON.parse(new TextDecoder().decode(bytes));
        if(physicsJson.Version!==3||!Array.isArray(physicsJson.PhysicsSettings))throw fail('avatar_physics_invalid','expected physics3.json');
        user.loadPhysics(bytes,bytes.byteLength);
        if(!user._physics)throw fail('avatar_physics_invalid','CubismPhysics creation failed');
      }else if(physicsBinding.status!=='unavailable')diagnostics.warnings.push(`物理文件未绑定：${(physicsBinding.errors||[]).join('；')||physicsBinding.status}`);
      for(const [field,method,limit]of[['Pose','loadPose','pose'],['UserData','loadUserData','userdata']])if(files[field]) {
        const bytes=await bounded(assetUrl(base,files[field]),LIMITS[limit],signal,fetchAsset);user[method](bytes,bytes.byteLength);
      }
      physics=physicsController(user,model,physicsJson,physicsBinding,diagnostics);
      modelSetting=new sdk.CubismModelSettingJson(descriptorBytes,descriptorBytes.byteLength);
      const layoutMatrix=identity();
      if(descriptor.Layout&&sdk.csmMap){const layout=new sdk.csmMap();modelSetting.getLayoutMap(layout);user.getModelMatrix().setupFromLayout(layout);layoutMatrix.set(user.getModelMatrix().getArray());layout.release();}
      model.update();const core=model.getModel(),drawables=core.drawables;
      user.createRenderer();const renderer=user.getRenderer();renderer.setClippingMaskBufferSize(512);renderer.startUp(gl);renderer.setIsPremultipliedAlpha(true);
      activeModels++;counted=true;contextReferences.set(gl,(contextReferences.get(gl)||0)+1);
      for(let index=0;index<files.Textures.length;index++) {
        const bytes=await bounded(assetUrl(base,files.Textures[index]),LIMITS.texture,signal,fetchAsset),loaded=await texture(gl,bytes,signal,budget,'none',{antialias,warnings:diagnostics.warnings,file:files.Textures[index]});
        textures.push(loaded.texture);renderer.bindTexture(index,loaded.texture);const {texture:gpuTexture,...info}=loaded;diagnostics.textures.push({file:files.Textures[index],...info});
      }
      diagnostics.textureBytes=budget.used;
      Object.assign(diagnostics.rendering,{baseTextureBytes:diagnostics.textures.reduce((total,texture)=>total+texture.baseBytes,0),
        mipmapBytes:diagnostics.textures.reduce((total,texture)=>total+texture.mipmapBytes,0),gpuTextureBytes:budget.used,
        textureFiltering:diagnostics.textures.every(texture=>texture.mipmaps)?'trilinear':diagnostics.textures.some(texture=>texture.mipmaps)?'mixed':'linear'});
      if(budget.used>=256*MiB)diagnostics.warnings.push(`纹理占用至少 ${budget.used/MiB} MiB，另需遮罩、解码及浏览器内存。`);
      const parameters=core.parameters,parameterIndices=new Map(parameters.ids.map((id,index)=>[id,index])),partDefaults=new Float32Array(core.parts.opacities);
      const nativePositions=drawables.vertexPositions.map(points=>new Float32Array(points));
      const bounds=visibleBounds(canvas,gl,renderer,sdk,measure(drawables,layoutMatrix,core.canvasinfo),layoutMatrix),mvp=new sdk.CubismMatrix44();
      const groupIds=name=>(descriptor.Groups||[]).filter(g=>g.Name===name).flatMap(g=>g.Ids||[]).filter(id=>parameterIndices.has(id));
      let eyeBlinkIds=groupIds('EyeBlink'),lipSyncIds=groupIds('LipSync'),config=settings;
      eyeBlink=sdk.CubismEyeBlink.create(modelSetting);
      player=animations(sdk,user,model,descriptor,modelSetting,base,signal,fetchAsset,catalog,diagnostics);modelSetting.release();modelSetting=null;
      const setParameter=(id,value)=>{const index=parameterIndices.get(id);if(disposed||index===undefined||!Number.isFinite(value))return;parameters.values[index]=Math.min(parameters.maximumValues[index],Math.max(parameters.minimumValues[index],value));};
      idle=idleController(sdk,parameters,setParameter,diagnostics,()=>new Set([...player.activeMotionParameters,...player.activeExpressionParameters]),catalog?.parameter_hints||[]);
      const configure=next=>{
        config=next||{};eyeBlinkIds=(config.eye_blink?.parameters||config.eye_blink?.ids||groupIds('EyeBlink')).filter(id=>parameterIndices.has(id));
        lipSyncIds=(config.lip_sync?.parameters||config.lip_sync?.ids||groupIds('LipSync')).filter(id=>parameterIndices.has(id));
        const vector=new sdk.csmVector();for(const id of eyeBlinkIds)vector.pushBack(sdk.CubismFramework.getIdManager().getId(id));eyeBlink.setParameterIds(vector);
        player.configureEffects(eyeBlinkIds,lipSyncIds);
        diagnostics.effects={eyeBlinkIds:[...eyeBlinkIds],lipSyncIds:[...lipSyncIds],unmatched:[...(config.eye_blink?.parameters||[]),...(config.lip_sync?.parameters||[])].filter(id=>!parameterIndices.has(id))};
        idle.configure(config.idle);
      };configure(settings);
      return {
        gl,model,core,parameters,drawables,bounds,descriptor,nativePositions,layoutMatrix,diagnostics,
        motionGroups:player.motionGroups,expressionNames:player.expressionNames,loadMotion:player.loadMotion,loadExpression:player.loadExpression,
        playMotion:player.playMotion,playExpression:player.playExpression,stopMotions:player.stopMotions,clearExpression:player.clearExpression,isMotionPlaying:player.isMotionPlaying,stopSound:player.stopSound,setSoundMuted:player.setSoundMuted,
        setPhysicsEnabled:physics.setEnabled,
        setIdleActive:idle.setActive,
        get activeMotionParameters(){return player.activeMotionParameters;},get activeExpressionParameters(){return player.activeExpressionParameters;},get eyeBlinkIds(){return [...eyeBlinkIds];},get lipSyncIds(){return [...lipSyncIds];},configure,setParameter,
        updateEyeBlink(dt=1/30,ids){
          if(disposed||config.eye_blink?.enabled===false)return false;
          const selected=ids||eyeBlinkIds,free=selected.filter(id=>parameterIndices.has(id)&&!player.activeMotionParameters.has(id));
          if(!free.length)return false;const vector=new sdk.csmVector();for(const id of free)vector.pushBack(sdk.CubismFramework.getIdManager().getId(id));eyeBlink.setParameterIds(vector);
          eyeBlink.updateParameters(model,Math.max(0,Math.min(.1,dt)));return true;
        },
        setLipSync(value){if(config.lip_sync?.enabled===false)return;for(const id of lipSyncIds)if(!player.activeMotionParameters.has(id))setParameter(id,value);},
        resetParameters(){if(!disposed){model.loadParameters();core.parts.opacities.set(partDefaults);model.setModelOapcity(1);}},
        update(dt=1/30,afterMotion){if(disposed)return;const seconds=Math.max(0,Math.min(.1,Number.isFinite(dt)?dt:0));
          // Stable source -> motion -> expression -> unoccupied automatic idle
          // -> optional effects -> physics -> pose -> Core. Author curves win.
          player.update(seconds);idle.update(seconds);if(typeof afterMotion==='function')afterMotion();physics.evaluate(seconds);if(user._pose)user._pose.updateParameters(model,seconds);model.update();
          for(let i=0;i<nativePositions.length;i++)nativePositions[i].set(drawables.vertexPositions[i]);
        },
        hitTest(name,x,y){const area=(descriptor.HitAreas||[]).find(a=>a.Name===name||a.Id===name);if(!area)return false;return user.isHit(sdk.CubismFramework.getIdManager().getId(area.Id),x,y);},
        render(matrix){if(disposed||gl.isContextLost())return;if(!matrix||matrix.length!==16||!Array.from(matrix).every(Number.isFinite))throw fail('avatar_matrix_invalid');
          diagnostics.rendering.canvasWidth=canvas.width;diagnostics.rendering.canvasHeight=canvas.height;
          gl.viewport(0,0,canvas.width,canvas.height);gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);mvp.setMatrix(multiply(matrix,layoutMatrix));renderer.setMvpMatrix(mvp);renderer.setModelColor(1,1,1,model.getModelOapcity());renderer.setRenderState(null,[0,0,canvas.width,canvas.height]);renderer.drawModel();
          const error=gl.getError();if(error===gl.OUT_OF_MEMORY)throw fail('avatar_gpu_out_of_memory','Choose a smaller model');
        },
        dispose(){if(disposed)return;disposed=true;idle.dispose();player.dispose();sdk.CubismEyeBlink.delete(eyeBlink);eyeBlink=null;for(const t of textures)if(!gl.isContextLost())gl.deleteTexture(t);textures.length=0;user.release();releaseContext();}
      };
    }catch(error){idle?.dispose();player?.dispose();modelSetting?.release();sdk.CubismEyeBlink.delete(eyeBlink);for(const t of textures)if(!gl.isContextLost())gl.deleteTexture(t);user.release();releaseContext();throw error;}
    function releaseContext(){
      if(counted){activeModels--;counted=false;const count=(contextReferences.get(gl)||1)-1;contextReferences.set(gl,count);if(count===0)sdk.releaseCubismContext?.(gl);}
      if(activeModels===0)sdk.CubismRenderer_WebGL.doStaticRelease();
    }
  }
  window.AmadeusAvatarResources=Object.freeze({bounded,assetUrl,texture,LIMITS,identity,multiply,fail,idleController,renderingMode,renderingDiagnostics});
  window.AmadeusCubismRuntime=Object.freeze({load});
})();
