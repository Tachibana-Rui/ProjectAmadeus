/* Cubism 2.1 compatibility adapter. Uses the existing local live2d21.min.js. */
'use strict';
(() => {
  let nextContext=0;
  async function load({canvas,modelUrl='/assets/kurisu/kurisu.model.json',signal,fetchAsset=fetch,settings={}}={}) {
    const shared=window.AmadeusAvatarResources;
    if(!shared||!window.Live2DModelWebGL||!window.Live2D)throw new Error('avatar_cubism2_runtime_unavailable');
    const {bounded,assetUrl,texture,LIMITS,multiply,identity,fail}=shared;
    if(!(canvas instanceof HTMLCanvasElement))throw fail('avatar_canvas_invalid');
    const url=new URL(modelUrl,location.href);
    if(url.origin!==location.origin||!/^\/(assets\/|api\/live2d\/models\/[^/]+\/assets\/)/.test(url.pathname))throw fail('avatar_descriptor_invalid');
    const base=new URL('.',url),bytes=await bounded(url.href,LIMITS.descriptor,signal,fetchAsset);
    const descriptor=JSON.parse(new TextDecoder().decode(bytes));
    if(!descriptor.model||!Array.isArray(descriptor.textures)||!descriptor.textures.length||descriptor.textures.length>32)throw fail('avatar_descriptor_invalid','expected Cubism 2 model.json');
    const antialias=shared.renderingMode(settings),warnings=['Cubism 2 原始模型；未声明标准动作、眨眼或口型组。'];
    const gl=canvas.getContext('webgl',{alpha:true,premultipliedAlpha:true,antialias:antialias!=='off',preserveDrawingBuffer:false});
    if(!gl)throw fail('avatar_webgl_unavailable');
    const rendering=shared.renderingDiagnostics(gl,antialias,warnings);
    // The legacy SDK has no public model destructor. Track every GL allocation
    // through a context proxy and delete it without touching other canvases.
    const objects=new Map(),creators={createBuffer:'deleteBuffer',createTexture:'deleteTexture',createFramebuffer:'deleteFramebuffer',createRenderbuffer:'deleteRenderbuffer',createProgram:'deleteProgram',createShader:'deleteShader'};
    const proxy=new Proxy(gl,{get(target,key){
      const value=Reflect.get(target,key,target);
      if(typeof value!=='function')return value;
      if(creators[key])return (...args)=>{const object=value.apply(target,args);if(object)objects.set(object,creators[key]);return object;};
      if(typeof key==='string'&&key.startsWith('delete'))return object=>{objects.delete(object);return value.call(target,object);};
      return value.bind(target);
    }});
    const contextId=nextContext++,textures=[],textureInfo=[],budget={used:0,maximum:768*1024*1024,remainingTextures:descriptor.textures.length};
    let model,disposed=false,config=settings,eyeBlink,idle;
    const release=()=>{
      if(disposed)return;disposed=true;
      for(const t of textures)if(!gl.isContextLost())gl.deleteTexture(t);textures.length=0;
      if(!gl.isContextLost())for(const [object,method]of objects)gl[method](object);
      objects.clear();delete Live2D.glContext[contextId];delete Live2D.frameBuffers[contextId];delete Live2D.fTexture[contextId];
      if(eyeBlink)window.AmadeusCubismFramework?.CubismEyeBlink.delete(eyeBlink);eyeBlink=null;
      idle?.dispose();idle=null;
      model=null;
    };
    try {
      const moc=await bounded(assetUrl(base,descriptor.model),LIMITS.moc,signal,fetchAsset);signal?.throwIfAborted();
      const header=new Uint8Array(moc,0,Math.min(3,moc.byteLength));
      if(String.fromCharCode(...header)!=='moc')throw fail('avatar_model_invalid','expected Cubism 2 .moc');
      Live2D.setGL(proxy,contextId);model=Live2DModelWebGL.loadModel(moc,contextId);
      if(!model||Live2D.getError())throw fail('avatar_model_invalid','Cubism 2 parser failed');
      model.setPremultipliedAlpha(true);
      for(let i=0;i<descriptor.textures.length;i++) {
        const resource=await bounded(assetUrl(base,descriptor.textures[i]),LIMITS.texture,signal,fetchAsset);
        const loaded=await texture(gl,resource,signal,budget,'flipY',{antialias,warnings,file:descriptor.textures[i]});textures.push(loaded.texture);model.setTexture(i,loaded.texture);
        const {texture:gpuTexture,...info}=loaded;textureInfo.push({file:descriptor.textures[i],...info});
      }
      Object.assign(rendering,{baseTextureBytes:textureInfo.reduce((total,texture)=>total+texture.baseBytes,0),mipmapBytes:textureInfo.reduce((total,texture)=>total+texture.mipmapBytes,0),gpuTextureBytes:budget.used,
        textureFiltering:textureInfo.every(texture=>texture.mipmaps)?'trilinear':textureInfo.some(texture=>texture.mipmaps)?'mixed':'linear'});
      model.saveParam();model.update();
      const width=model.getCanvasWidth(),height=model.getCanvasHeight();
      if(!(width>0&&height>0))throw fail('avatar_model_invalid','invalid model canvas');
      // The pinned SDK stores author parameter IDs in the model context; inspect
      // them before getParamIndex(), which otherwise silently creates new IDs.
      const context=model.getModelContext(),nativeIds=(context._$pb||[]).slice(0,context._$qo).map(id=>id.toString());
      // Older model canvases can contain large author margins. Fit the actual
      // transformed meshes, without modifying their positions or source files.
      const bounds={left:Infinity,right:-Infinity,bottom:Infinity,top:-Infinity};
      for(let index=0;index<context._$aS.length;index++) {
        const points=model.getTransformedPoints(index);if(!points)continue;
        for(let i=0;i+1<points.length;i+=2){bounds.left=Math.min(bounds.left,points[i]);bounds.right=Math.max(bounds.right,points[i]);bounds.bottom=Math.min(bounds.bottom,-points[i+1]);bounds.top=Math.max(bounds.top,-points[i+1]);}
      }
      if(!(bounds.right>bounds.left&&bounds.top>bounds.bottom))Object.assign(bounds,{left:0,right:width,bottom:-height,top:0});
      const known=new Set(nativeIds),indices=new Map(nativeIds.map(id=>[id,model.getParamIndex(id)]));
      const parameters={ids:nativeIds,values:context._$_2,minimumValues:context._$Rr,maximumValues:context._$Or,defaultValues:new Float32Array(context._$_2)};
      const emptyDrawables={ids:[],vertexPositions:[],indices:[],opacities:[],parentPartIndices:[],count:0};
      const diagnostics={sdk:`Cubism ${Live2D.getVersionStr()}`,maxTextureSize:gl.getParameter(gl.MAX_TEXTURE_SIZE),textureBytes:budget.used,textureBudgetBytes:budget.maximum,textures:textureInfo,rendering,warnings,animations:{},physics:{file:null,source:'unavailable',status:'unavailable',state:'unavailable',enabled:false,evaluations:0,inputs:[],outputs:[]}};
      const sdk=window.AmadeusCubismFramework;
      if(sdk)eyeBlink=sdk.CubismEyeBlink.create();
      if(sdk)idle=shared.idleController(sdk,parameters,setParameter,diagnostics);
      else diagnostics.idle={implementation:'unavailable',enabled:false,state:'runtime_unavailable',parameters:[],active_parameters:[]};
      let lipSyncIds=[],eyeBlinkIds=[];
      function configure(next){
        config=next||{};lipSyncIds=(config.lip_sync?.parameters||config.lip_sync?.ids||[]).filter(id=>known.has(id));eyeBlinkIds=(config.eye_blink?.parameters||config.eye_blink?.ids||[]).filter(id=>known.has(id));
        if(eyeBlink){const ids=new sdk.csmVector();for(const id of eyeBlinkIds)ids.pushBack(id);eyeBlink.setParameterIds(ids);}
        diagnostics.effects={eyeBlinkIds:[...eyeBlinkIds],lipSyncIds:[...lipSyncIds],unmatched:[...(config.eye_blink?.parameters||[]),...(config.lip_sync?.parameters||[])].filter(id=>!known.has(id))};
        idle?.configure(config.idle);
      }
      configure(settings);
      function setParameter(id,value){if(!disposed&&known.has(id)&&Number.isFinite(value))model.setParamFloat(indices.get(id),value);}
      const flip=identity();flip[5]=-1;
      const noAnimation=async()=>false;
      return {
        gl,model,descriptor,parameters,drawables:emptyDrawables,core:{parameters,parts:{ids:[]},drawables:emptyDrawables},nativePositions:[],layoutMatrix:identity(),
        bounds:Object.freeze(bounds),
        diagnostics,
        motionGroups:Object.freeze({}),expressionNames:Object.freeze([]),activeMotionParameters:new Set(),activeExpressionParameters:new Set(),
        get lipSyncIds(){return [...lipSyncIds];},get eyeBlinkIds(){return [...eyeBlinkIds];},configure,setParameter,
        loadMotion:noAnimation,loadExpression:noAnimation,playMotion:noAnimation,playExpression:noAnimation,
        isMotionPlaying:()=>false,stopMotions(){},clearExpression(){},stopSound(){},setSoundMuted(){},setIdleActive:value=>idle?.setActive(value),
        updateEyeBlink(dt=1/30){
          if(disposed||!eyeBlink||config.eye_blink?.enabled===false||!eyeBlinkIds.length)return false;
          // The standard SDK blink timer drives only explicitly selected,
          // existing legacy eyelid parameters. The neutral default stays still.
          eyeBlink.updateParameters({setParameterValueById:setParameter},Math.max(0,Math.min(.1,dt)));return true;
        },
        setLipSync(value){if(config.lip_sync?.enabled!==false)for(const id of lipSyncIds)setParameter(id,value);},
        resetParameters(){if(!disposed)model.loadParam();},
        update(dt=1/30,afterMotion){if(disposed)return;idle?.update(Math.max(0,Math.min(.1,Number.isFinite(dt)?dt:0)));if(typeof afterMotion==='function')afterMotion();model.update();},
        hitTest(name,x,y){
          const area=(descriptor.hit_areas||[]).find(a=>a.name===name||a.id===name);if(!area||disposed)return false;
          const index=model.getDrawDataIndex(area.id),points=model.getTransformedPoints(index);if(!points)return false;
          let left=Infinity,right=-Infinity,top=Infinity,bottom=-Infinity;
          for(let i=0;i<points.length;i+=2){left=Math.min(left,points[i]);right=Math.max(right,points[i]);top=Math.min(top,points[i+1]);bottom=Math.max(bottom,points[i+1]);}
          return x>=left&&x<=right&&-y>=top&&-y<=bottom;
        },
        render(matrix){if(disposed||gl.isContextLost())return;if(!matrix||matrix.length!==16||!Array.from(matrix).every(Number.isFinite))throw fail('avatar_matrix_invalid');
          rendering.canvasWidth=canvas.width;rendering.canvasHeight=canvas.height;
          gl.viewport(0,0,canvas.width,canvas.height);gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);model.setMatrix(multiply(matrix,flip));model.draw();
          const error=gl.getError();if(error===gl.OUT_OF_MEMORY)throw fail('avatar_gpu_out_of_memory');
        },dispose:release
      };
    }catch(error){release();throw error;}
  }
  window.AmadeusCubism2Runtime=Object.freeze({load});
})();
