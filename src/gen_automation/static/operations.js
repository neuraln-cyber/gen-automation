(() => {
  "use strict";
  const find = (q, root=document) => root.querySelector(q);
  const all = (q, root=document) => Array.from(root.querySelectorAll(q));
  const el = (tag, text, cls="") => {
    const node = document.createElement(tag);
    node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  const button = (name, action) => {
    const b = el("button", name, "secondary-button");
    b.type="button"; b.onclick=action; return b;
  };
  const link = (name, href) => {
    const a=el("a",name); a.href=href; return a;
  };
  const group = (...nodes) => {
    const row=el("div",null,"ops-row");
    row.append(...nodes); return row;
  };
  const meta = text => el("small",text,"muted");
  const block = (...nodes) => {
    const box=el("div",null,"ops-box");box.append(...nodes);return box;
  };
  const panel=find("[data-ops]");
  let token=panel?.dataset.token;
  async function api(path, body=null, method=body?"POST":"GET") {
    const response=await fetch("/dashboard/studio/"+path, {
      method,cache:"no-store",credentials:"same-origin",redirect:"error",
      headers:method==="GET"?{}:{"Content-Type":"application/json","X-CSRF-Token":token},
      body:body?JSON.stringify(body):undefined,
    });
    if(!response.ok) throw new Error(response.status===409?
      "This changed or the name is already in use. Refresh or choose another name.":
      "Unable to update. Check your session and refresh.");
    return response.json();
  }
  function headline(data) {
    const w=data.worker;
    let stage=w.stage;
    const running=data.rows.find(r=>r.attempts?.running);
    if(running && ["Ready","Loading models / ComfyUI"].includes(stage)) stage="Rendering · "+running.title;
    if(w.percent!=null) stage+=" · "+w.percent+"%";
    if(w.speed!=null) stage+=" · "+w.speed+"% / min";
    const line=group(block(meta("IMAGE WORKER"),el("strong",stage)),
      block(meta("Status age"),el("strong",w.age==null?"Unknown":w.age+"s")),
      block(meta("Shared GPU session"),el("strong",w.billed==null?"—":Math.floor(w.billed/60)+" min")),
      block(meta("Session cost ceiling"),el("strong",w.cost_limit==null?"—":"$"+w.cost_limit.toFixed(3))));
    line.classList.add("ops-highlight");return line;
  }
  if(panel) {
    const pane=find("[data-pane]"),notice=find("[data-notice]"),tools=find("[data-video-tools]");
    let page=0,view="queue",busy=false,drag=null,query={},last="",epoch=0;
    function showQueue(data){
      const ids=data.rows.map(r=>r.version);
      const change=async (row,action,pos)=>{
        if(busy)return;
        busy=true;
        const order=action==="order"?ids.filter(x=>x!==row.version):[];
        if(action==="order") order.splice(pos,0,row.version);
        try {
          epoch++;
          const next=await api("queue",{action,order,version:row.version,revision:data.revision});
          notice.textContent=action==="pause"?"Paused after in-flight work.":"Queue updated.";
          last=JSON.stringify(next.rows);showQueue(next);
        } catch(e){notice.textContent=e.message;} finally{busy=false;}
      };
      const cards=data.rows.map((r,i)=>{
        const controls=el("div",null,"ops-bar");
        if(i>0)controls.append(button("First",()=>change(r,"order",0)),button("↑",()=>change(r,"order",i-1)));
        if(i<ids.length-1)controls.append(button("↓",()=>change(r,"order",i+1)));
        if(r.remaining)controls.append(button(r.paused?"Resume":"Pause",()=>change(r,r.paused?"resume":"pause")));
        const row=group(el("strong",String(i+1)),
          block(link(r.title,"/dashboard/releases/"+r.id+"/status"),
          meta((r.paused?"Paused · ":"")+r.saved+" / "+r.total+" saved · "+r.flight+" in flight · "+r.remaining+" waiting batches")),controls);
        row.draggable=true;
        row.ondragstart=()=>{drag=r;};
        row.ondragend=()=>{drag=null;};
        row.ondragover=e=>{if(drag)e.preventDefault();};
        row.ondrop=e=>{e.preventDefault();if(drag&&drag!==r)change(drag,"order",i);drag=null;};
        return row;
      });
      pane.replaceChildren(headline(data),el("p",cards.length?
        "Drag to reorder or use the arrows. Pausing holds only waiting batches. In-flight batches finish normally.":
        "Queue empty. No scheduled image work.","muted"),...cards);
    }
    function render(data){
      if(view==="queue"){showQueue(data);return;}
      if(view==="favorites"){
        const favs=data.filter(item=>item.kind==="favorite");
        pane.replaceChildren(el("p",favs.length+" favorites · Open a saved image in its original set.","muted"),
          ...favs.map(item=>group(link(item.label,item.href),button("Remove",async()=>{
            try{await api("library/"+item.id,null,"DELETE");refresh();}catch(e){notice.textContent=e.message;}
          }))));
      }
      if(view==="statistics"){
        pane.replaceChildren(el("p","Latest 30 sets · Pace measures time between saves including gaps. Estimates use the current maximum hourly rate and exclude startup. Not a bill.","muted"),
          ...data.map(r=>group(block(link(r.title,"/dashboard/releases/"+r.id),meta(r.saved+" / "+r.total+" saved")),
            block(meta("Seconds / save"),el("strong",r.seconds??"—")),
            block(meta("Retries / failed"),el("strong",r.retries+" / "+r.failures)),
            block(meta("Est. per image / set"),el("strong",r.per_image?"$"+r.per_image+" / $"+r.projected:"—")))));
      }
      if(view==="transfers"){
        pane.replaceChildren(el("p","Latest 75 archives · Open a set for delivery actions.","muted"),
          ...data.map(r=>group(link(r.title,"/dashboard/review-tasks/"+r.task+"/delivery"),
            meta("ZIP · "+r.archive),meta("MEGA · "+(r.mega?r.mega+" "+r.done+"/"+r.total:"Not queued")))));
      }
      if(view==="videos"){
        find("[data-prev]").disabled=page===0;
        find("[data-next]").disabled=!data.more;
        pane.replaceChildren(el("p","Page "+(page+1)+" · "+data.items.length+" videos","muted"),...data.items.map(v=>{
          const check=el("input");check.type="checkbox";check.dataset.clip=v.id;
          const time=new Date(v.created).toLocaleString();
          check.setAttribute("aria-label","Select "+time);
          const base="/api/v1/i2v/outputs/"+v.id+"/download";
          const preview=link("View",base);preview.target="_blank";preview.rel="noreferrer";
          return group(check,el("strong",time),meta(v.width+" × "+v.height+" · "+(v.ms/1000).toFixed(2)+" s"),preview,link("Download",base+"?attachment=true"));
        }));
      }
    }
    async function refresh(next=view,force=true){
      if(busy||drag||(!force&&document.hidden))return;
      const seq=++epoch;
      view=next;
      tools.hidden=view!=="videos";
      all("[data-view]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.view===view)));
      if(force){pane.replaceChildren();notice.textContent="Loading…";}
      pane.setAttribute("aria-busy","true");
      try{
        const data=view==="videos"?await api("videos",{...query,page}):await api(view==="queue"?"live":view);
        if(seq!==epoch||busy||drag)return;
        if(!force&&view==="queue"&&last===JSON.stringify(data.rows)){
          pane.firstElementChild?.replaceWith(headline(data));
        }else{
          render(data);last=JSON.stringify(data.rows);
        }
        notice.textContent="";
      }catch(e){if(seq===epoch)notice.textContent="Update failed. Check your session and refresh.";}
      finally{if(seq===epoch)pane.setAttribute("aria-busy","false");}
    }
    all("[data-view]").forEach(b=>b.onclick=()=>refresh(b.dataset.view));
    find("[data-refresh]").onclick=()=>refresh();
    const inspect=button("Check image activity",async()=>{
      inspect.disabled=true;
      try{signal.textContent=(await api("activity",{})).signal;}
      catch{signal.textContent="Activity unavailable.";}
      finally{inspect.disabled=false;}
    });
    const signal=el("output");
    notice.before(group(inspect,signal));
    find("form",tools).onsubmit=e=>{
      e.preventDefault();const f=new FormData(e.target);
      const params={q:f.get("search")||""};
      for(const field of ["start","end"])if(f.get(field)){
        const d=new Date(f.get(field)+"T00:00:00");
        if(field==="end")d.setDate(d.getDate()+1);
        params[field]=d.toISOString();
      }
      page=0;query=params;refresh();
    };
    find("[data-next]").onclick=()=>{page++;refresh();};
    find("[data-prev]").onclick=()=>{page=Math.max(0,page-1);refresh();};
    find("[data-all]").onclick=()=>{
      const clips=all("[data-clip]"),value=clips.some(c=>!c.checked);
      clips.forEach(c=>c.checked=value);
    };
    find("[data-download]").onclick=async e=>{
      const selected=all("[data-clip]:checked"),b=e.currentTarget;
      if(!selected.length){notice.textContent="Select at least one video.";return;}
      b.disabled=true;
      for(const clip of selected){
        if(!clip.isConnected)break;
        const a=link("Download","/api/v1/i2v/outputs/"+clip.dataset.clip+"/download?attachment=true");
        a.download="";document.body.append(a);a.click();a.remove();
        await new Promise(resolve=>setTimeout(resolve,900));
      }
      b.disabled=false;
    };
    refresh(location.hash==="#videos"?"videos":location.hash==="#transfers"?"transfers":"queue");
    setInterval(()=>{if(view==="queue"||view==="transfers")refresh(view,false);},15000);
  }
  const live=find("[data-generation-progress]");
  if(live){
    const summary=el("div");
    live.prepend(summary);
    const update=async ()=>{
      if(document.hidden)return;
      try{
        const data=await api("live");
        const row=data.rows.find(r=>location.pathname.includes(r.id));
        summary.replaceChildren(headline(data),link(row?.paused?"Paused · Open queue to resume":"Manage queue →","/dashboard/studio"));
      }catch{summary.replaceChildren(meta("Worker status unavailable."));}
    };
    update();setInterval(update,15000);
  }
  const recover=find("[data-continue]");
  if(recover)recover.onclick=async()=>{
    if(!confirm("Queue only the missing "+recover.dataset.count+" images in a separate continuation? Existing files will stay in their original set."))return;
    recover.disabled=true;
    try{
      token=(await api("library")).csrf;
      await api("continue/"+recover.dataset.continue+"?expected="+recover.dataset.count,{});
      location.assign("/dashboard/studio");
    }catch{recover.textContent="Check queue · already continued or not verifiable";}
  };
  const form=find("[data-automation-form]"),bar=find("[data-automation-presets]");
  async function library(){
    const data=await api("library");token=data.csrf;return data.items;
  }
  if(form&&bar&&find("#batch-plan-data",form)){
    const shelf=el("details",null,"ops-shelf"),title=el("summary","Studio library · drafts, characters, outfits & prompts");
    const kind=el("select"),name=el("input"),list=el("select"),snippet=el("textarea"),msg=el("output");
    name.placeholder="Save as…";name.maxLength=100;snippet.placeholder="Prompt or outfit trigger words";
    kind.setAttribute("aria-label","Library type");list.setAttribute("aria-label","Saved item");
    name.setAttribute("aria-label","Name");snippet.setAttribute("aria-label","Reusable words");
    for(const k of ["draft","character","outfit","snippet"])kind.add(new Option(k[0].toUpperCase()+k.slice(1),k));
    const read=()=>{
      const detail={};form.dispatchEvent(new CustomEvent("studio:read",{detail}));
      if(!detail.batches)throw new Error("Complete the batch plan first.");
      for(const field of ["title","seed"])detail[field]=form.elements.namedItem(field)?.value;
      return detail;
    };
    const run=fn=>async()=>{
      try{msg.textContent="";await fn();}catch(e){msg.textContent=e.message;}
    };
    const refresh=async()=>{
      const items=await library();
      list.replaceChildren(...items.filter(i=>i.kind===kind.value).map(i=>new Option(i.name,i.id)));
      snippet.hidden=kind.value==="draft";
      list.multiple=kind.value==="outfit";rotate.hidden=!list.multiple;
      list.disabled=!list.options.length;
      msg.textContent=kind.value==="outfit"?"Save a LoRA stack with its trigger. Select several to preview separate drafts. Save each draft before navigating away.":kind.value==="character"?"Restores your character settings and LoRAs. Keeps the current batches.":"";
    };
    const chosen=async()=>{
      if(!list.value)throw new Error("Choose a saved item first.");
      return api("library/"+list.value);
    };
    let backup=null;
    const apply=saved=>{
      form.dispatchEvent(new CustomEvent("studio:apply",{detail:saved}));
      if(!saved.ok)throw new Error(saved.warning||"Check the saved batch settings.");
      for(const key of ["title","seed"]){
        const field=form.elements.namedItem(key);
        if(field&&typeof saved[key]==="string"){
          field.value=saved[key];field.dispatchEvent(new Event("input",{bubbles:true}));
        }
      }
      msg.textContent=saved.warning||"Loaded into this draft. Check settings before submitting.";
    };
    const save=button("Save copy",run(async()=>{
      if(!name.value.trim())throw new Error("Give this copy a name.");
      const data=kind.value==="snippet"?{}:read();
      if(kind.value!=="draft"){delete data.batches;delete data.title;delete data.seed;}
      if(kind.value==="outfit")data.profile={loras:data.profile.loras};
      data.words=kind.value==="draft"?"":snippet.value.trim();
      if(kind.value==="snippet"&&!data.words) throw new Error("Add some text to save.");
      const {id}=await api("library",{kind:kind.value,name:name.value.trim(),payload:data});
      await refresh();list.value=id;msg.textContent="Saved for this account.";
    }));
    const load=button("Apply",run(async()=>{
      const data=await chosen();backup=read();
      if(kind.value==="draft"){apply(data);return;}
      const next=structuredClone(backup);
      if(kind.value==="character")next.profile=data.profile;
      if(kind.value==="outfit"){
        const stack=next.profile.loras;
        for(const entry of data.profile.loras){
          const old=stack.find(l=>l.approval_id===entry.approval_id);
          if(old)Object.assign(old,entry);else stack.push(entry);
        }
        if(stack.length>all("[data-lora-native-slot]",form).length)throw new Error("Not enough LoRA slots.");
      }
      if(data.words)for(const batch of next.batches)batch.prompt=[batch.prompt,data.words].filter(Boolean).join(", ");
      apply(next);
    }));
    const diff=button("Compare",run(async()=>{
      const data=await chosen(),current=read();
      const fields=data.profile?.fields||{};
      const changes=Object.keys(fields).filter(k=>current.profile.fields[k]!==fields[k])
        .map(k=>k.replaceAll("_"," ")+": "+String(current.profile.fields[k]||"—").slice(0,40)+" → "+String(fields[k]).slice(0,40));
      if(data.profile?.loras&&JSON.stringify(data.profile.loras)!==JSON.stringify(current.profile.loras))changes.push("LoRA stack differs");
      if(data.batches&&JSON.stringify(data.batches)!==JSON.stringify(current.batches))changes.push("Batch plan differs");
      msg.textContent=changes.join(" · ")||data.words||"No settings differences.";
    }));
    const undo=button("Undo load",run(()=>{
      if(!backup)throw new Error("No earlier draft to restore.");
      apply(backup);backup=null;
    }));
    const rotate=button("Rotate outfits",run(async()=>{
      const selections=Array.from(list.selectedOptions);
      if(!selections.length)throw new Error("Select the outfits to rotate through.");
      const base=read();
      const plans=[];
      for(const opt of selections){
        const saved=await api("library/"+opt.value);
        const plan=structuredClone(base);
        for(const entry of saved.profile.loras){
          const old=plan.profile.loras.find(l=>l.approval_id===entry.approval_id);
          if(old)Object.assign(old,entry);else plan.profile.loras.push(entry);
        }
        if(plan.profile.loras.length>all("[data-lora-native-slot]",form).length)throw new Error("Not enough LoRA slots.");
        if(saved.words)for(const batch of plan.batches)batch.prompt=[batch.prompt,saved.words].filter(Boolean).join(", ");
        plan.title=(base.title||"Set")+" · "+opt.text;
        plans.push(plan);
      }
      backup=base;
      apply(plans[0]);
      let i=0;
      const picker=el("div",null,"ops-bar");
      for(const plan of plans)picker.append(button(plan.title,run(()=>{
        apply(plan);i=plans.indexOf(plan);msg.textContent="Variation "+(i+1)+" of "+plans.length+".";
      })));
      variations.replaceChildren(picker);
      msg.textContent="Choose a variation. Review each and save or queue separately. No images submitted.";
    }));
    const variations=el("div");
    rotate.hidden=true;
    const sample=button("Test one",run(async()=>{
      backup=read();
      const tag=(backup.title||"Draft").slice(0,65)+" · full "+new Date().toISOString();
      const {id}=await api("library",{kind:"draft",name:tag,payload:backup});
      kind.value="draft";await refresh();list.value=id;
      const data=structuredClone(backup);
      data.batches=[{...data.batches[0],image_count:1}];
      data.title=(backup.title||"Set")+" · test";
      apply(data);msg.textContent="One-image draft. Full plan saved as "+tag+" for later.";
    }));
    const remove=button("Delete copy",run(async()=>{
      if(list.value&&confirm("Delete just this saved copy?")){
        await api("library/"+list.value,null,"DELETE");await refresh();
      }
    }));
    kind.onchange=run(refresh);
    shelf.ontoggle=()=>{if(shelf.open)run(refresh)();};
    shelf.append(title,group(kind,name,snippet,save),group(list,load,diff,undo,sample,rotate,remove),variations,msg);
    bar.after(shelf);
  }
  const cards=all("[data-review-asset]");
  if(cards.length){
    const history=[],tools=el("div",null,"ops-bar"),notice=el("output");
    const selected=()=>all("[data-asset-select]:checked").map(c=>c.closest("[data-review-asset]")).filter(Boolean);
    let undoing=false;
    document.addEventListener("studio:decide",({detail})=>{
      if(!undoing&&["accept","reject"].includes(detail.previous)&&!detail.annotated&&detail.previous!==detail.decision){
        history.push(detail);undo.disabled=false;
      }
    });
    const undo=button("Undo decision",()=>{
      const last=history.pop();
      undo.disabled=!history.length;
      const row=document.getElementById("asset-"+last.assetId);
      const b=row&&find('button[data-decision="'+last.previous+'"]',row);
      if(!b||b.disabled||row.dataset.decision!==last.decision){
        notice.textContent="Decision changed. Check the image before editing.";return;
      }
      undoing=true;
      try{b.click();}finally{undoing=false;}
    });
    undo.disabled=true;
    const dialog=el("dialog",null,"ops-compare");
    document.body.append(dialog);
    const compare=button("Compare two",()=>{
      const pair=selected();
      if(pair.length!==2){notice.textContent="Select two images to compare.";return;}
      dialog.replaceChildren(button("Close",()=>dialog.close()),group(...pair.map(card=>{
        const img=el("img");img.src=card.dataset.assetPreviewUrl;img.alt=card.dataset.assetLabel;
        return block(img,meta(img.alt));
      })));
      dialog.showModal();
    });
    const fav=button("Favorite selected",async()=>{
      const selectedCards=selected();
      if(!selectedCards.length){notice.textContent="Select images first.";return;}
      fav.disabled=true;
      try{
        const items=await library();
        let count=0;
        for(const row of selectedCards){
          const id=row.dataset.assetId;
          if(items.some(i=>i.kind==="favorite"&&i.name===id))continue;
          await api("library",{kind:"favorite",name:id,payload:{path:location.pathname,label:row.dataset.assetLabel}});
          count++;
        }
        notice.textContent=count+" favorites added to Operations.";
      }catch(e){notice.textContent=e.message;}finally{fav.disabled=false;}
    });
    tools.append(undo,compare,fav,notice);
    find("[data-bulk-action-form]")?.before(tools);
  }
  const animations=location.pathname==="/dashboard/animations";
  if(animations)find("main")?.prepend(link("Video library & bulk downloads →","/dashboard/studio#videos"));
})();
