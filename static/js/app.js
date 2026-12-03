document.addEventListener("DOMContentLoaded",()=>{
 document.querySelectorAll("[data-password-toggle]").forEach(button=>{
   const input=document.getElementById(button.getAttribute("aria-controls"));
   if(!input)return;
   button.addEventListener("click",()=>{
     const visible=input.type==="password";
     input.type=visible?"text":"password";
     const label=button.querySelector("[data-password-label]");
     if(label)label.textContent=visible?"Ocultar":"Mostrar";
     else button.textContent=visible?"Ocultar":"Mostrar";
     button.setAttribute("aria-label",visible?"Ocultar contraseña":"Mostrar contraseña");
     button.setAttribute("aria-pressed",String(visible));
   });
 });
 const file=document.querySelector('input[type="file"]'),fileName=document.getElementById("file-name");
 if(file&&fileName)file.addEventListener("change",()=>fileName.textContent=file.files.length?file.files[0].name:"No hay ningún archivo seleccionado");
 const form=document.getElementById("attendance-form"),dateForm=document.getElementById("attendance-date-form"),confirmForm=document.getElementById("attendance-confirm-form");
 const selects=[...document.querySelectorAll(".status-select")],mark=document.getElementById("mark-all");
 const ids={"Presente":"count-present","Falta":"count-absent","Retardo":"count-late","Justificada":"count-justified"};
 function update(){
   const counts={"Presente":0,"Falta":0,"Retardo":0,"Justificada":0};
   selects.forEach(s=>{counts[s.value]=(counts[s.value]||0)+1;s.className="status-select "+({"Presente":"st-present","Falta":"st-absent","Retardo":"st-late","Justificada":"st-justified"}[s.value]||"");});
   Object.entries(ids).forEach(([status,id])=>{const el=document.getElementById(id);if(el)el.textContent=counts[status]||0;});
 }
 let dirty=Boolean(confirmForm)||(form&&form.dataset.unsaved==="true");
 if(form)form.addEventListener("input",event=>{if(event.target.id!=="student-search")dirty=true;});
 if(mark)mark.addEventListener("click",()=>{
   if(!selects.some(s=>s.value!=="Presente"))return;
   if(!window.confirm("Se marcará a todos los alumnos como presentes, incluidos los que no aparecen en la búsqueda. ¿Continuar?"))return;
   selects.forEach(s=>s.value="Presente");dirty=true;update();
 });
 selects.forEach(s=>s.addEventListener("change",update));update();
 const search=document.getElementById("student-search"),rows=[...document.querySelectorAll(".attendance-row")],empty=document.getElementById("search-empty");
 const normalize=value=>value.normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase().trim();
 if(search)search.addEventListener("input",()=>{
   const query=normalize(search.value);let visible=0;
   rows.forEach(row=>{row.hidden=!normalize(row.dataset.search).includes(query);if(!row.hidden)visible++;});
   if(empty)empty.hidden=visible!==0||rows.length===0;
 });
 if(dateForm)dateForm.addEventListener("submit",event=>{
   if(dirty&&!window.confirm("Hay cambios sin guardar. ¿Deseas descartarlos y consultar la fecha?"))event.preventDefault();
   else dirty=false;
 });
 [form,confirmForm].filter(Boolean).forEach(f=>f.addEventListener("submit",event=>{if(!event.defaultPrevented)dirty=false;}));
 document.addEventListener("click",event=>{
   const link=event.target.closest("a[href]");
   if(!dirty||!link||event.defaultPrevented||event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey||link.target||link.hasAttribute("download"))return;
   const destination=new URL(link.href,location.href);
   if(destination.origin===location.origin&&destination.pathname===location.pathname&&destination.search===location.search)return;
   if(!window.confirm("Hay cambios sin guardar. ¿Deseas descartarlos y salir?"))event.preventDefault();
   else dirty=false;
 });
 window.addEventListener("beforeunload",event=>{if(dirty){event.preventDefault();event.returnValue="";}});
 document.querySelectorAll("form").forEach(f=>f.addEventListener("submit",event=>{
   const button=event.submitter;
   if(event.defaultPrevented||!button)return;
   if(button.dataset.confirm&&!window.confirm(button.dataset.confirm)){event.preventDefault();return;}
   if(!button.dataset.loading)return;
   if(f.dataset.submitting==="true"){event.preventDefault();return;}
   f.dataset.submitting="true";
   f.setAttribute("aria-busy","true");
   button.setAttribute("aria-live","polite");
   setTimeout(()=>{button.disabled=true;button.textContent=button.dataset.loading;},0);
 }));
 window.addEventListener("pageshow",event=>{
   if(!event.persisted)return;
   if(form||confirmForm)dirty=true;
   document.querySelectorAll('form[data-submitting="true"]').forEach(f=>{
     f.dataset.submitting="false";f.removeAttribute("aria-busy");
     f.querySelectorAll("button[data-loading]").forEach(button=>{button.disabled=false;button.textContent=button.dataset.originalText;});
   });
 });
 document.querySelectorAll("button[data-loading]").forEach(button=>button.dataset.originalText=button.textContent);
});
