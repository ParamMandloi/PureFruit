(() => {
  'use strict';
  const form=document.getElementById('order-form');
  if(!form) return;
  // Prices are always supplied by the India-time server.
  // Refreshing the config handles the 5–6 Nov offer and automatic 7 Nov 00:00 IST expiry.
  let checkoutConfig=JSON.parse(document.getElementById('checkout-config').textContent);
  let plans=checkoutConfig.plans;
  const slots={morning:'8 – 9 AM',afternoon:'4 – 5 PM'};
  const submit=document.getElementById('submit-order');
  const csrf=document.querySelector('meta[name="csrf-token"]').content;
  const startField=form.elements.start_date;
  const phoneField=form.elements.phone;
  // Avoid clipping the last digit of phone numbers pasted from WhatsApp (+91, spaces).
  function normalizeIndianPhone(value){
    let digits=String(value||'').replace(/\D/g,'');
    if(digits.length===12 && digits.startsWith('91'))digits=digits.slice(2);
    else if(digits.length===11 && digits.startsWith('0'))digits=digits.slice(1);
    return digits;
  }
  phoneField.addEventListener('paste',event=>{
    const value=event.clipboardData?.getData('text');
    if(value===undefined)return;
    event.preventDefault();
    phoneField.value=normalizeIndianPhone(value);
  });
  phoneField.addEventListener('blur',()=>{phoneField.value=normalizeIndianPhone(phoneField.value);});
  let minStart=checkoutConfig.min_start;
  function applyCheckoutConfig(config){
    if(currentRef) return; // Existing orders retain the amount on their own UPI QR.
    checkoutConfig=config;
    plans=config.plans;
    minStart=config.min_start;
    // Only weekday dates appear in the mobile-friendly dropdown.
    const previous=startField.value;
    startField.replaceChildren(...config.start_dates.map(opt=>{
      const el=document.createElement('option');el.value=opt.value;el.textContent=opt.label;return el;
    }));
    if(config.start_dates.some(x=>x.value===previous))startField.value=previous;
    const banner=document.getElementById('dhanteras-banner');
    banner.hidden=!config.promo_active;
    document.querySelectorAll('.plan-price').forEach(el=>{
      const days=el.dataset.plan;
      el.textContent=`₹${Number(plans[days]).toLocaleString('en-IN')}`;
    });
    document.getElementById('dhanteras-savings').hidden=!config.promo_active;
    updateChoices();
  }
  async function refreshCheckoutConfig(){
    if(currentRef) return;
    try{
      const response=await fetch('/api/checkout-config',{cache:'no-store',credentials:'same-origin'});
      if(!response.ok) return;
      const config=await response.json();
      applyCheckoutConfig(config);
    }catch(e){ /* Server still verifies the correct price when placing an order. */ }
  }
  function updateChoices(){
    form.querySelectorAll('.plan-card').forEach(e=>e.classList.toggle('is-selected',e.querySelector('input').checked));
    form.querySelectorAll('.slot-card').forEach(e=>e.classList.toggle('is-selected',e.querySelector('input').checked));
    const days=Number(form.elements.plan_days.value);
    document.getElementById('summary-plan').textContent=`${days} delivery days`;
    document.getElementById('summary-price').textContent=`₹${Number(plans[days]).toLocaleString('en-IN')}`;
    document.getElementById('summary-regular-price').textContent=`₹${Number(checkoutConfig.regular_plans[days]).toLocaleString('en-IN')}`;
    document.getElementById('summary-slot').textContent=slots[form.elements.delivery_slot.value];
  }
  form.addEventListener('change',updateChoices);updateChoices();
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refreshCheckoutConfig();});
  window.addEventListener('focus',refreshCheckoutConfig);
  window.setInterval(refreshCheckoutConfig,60000);
  refreshCheckoutConfig();
  const error=document.getElementById('form-error');
  const success=document.getElementById('form-success');
  function showError(message){error.textContent=message;error.hidden=false;error.scrollIntoView({block:'nearest',behavior:'smooth'});}
  function showSuccess(message){success.textContent=message;success.hidden=false;success.scrollIntoView({block:'nearest',behavior:'smooth'});}
  async function jsonPost(path,data){
    const response=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},credentials:'same-origin',body:JSON.stringify(data)});
    const result=await response.json().catch(()=>({}));
    if(!response.ok && result.security_hold){
      // The exact historical network+browser signal triggered a security review.
      // This is not a statement about the visitor's personal identity.
      window.alert(result.error||'Unusual ordering activity detected. Please contact PureFruit.');
      throw new Error('Request held for security review. Contact PureFruit if this is a genuine order.');
    }
    if(!response.ok&&response.status!==202)throw new Error(result.error||'Something went wrong. Please try again.');
    return result;
  }
  let currentRef=null;
  let paymentIntent=null;
  const qrBox=document.getElementById('upi-checkout');
  const qrPrice=document.getElementById('upi-due');
  const qrImage=document.getElementById('upi-qr-image');
  const payApp=document.getElementById('upi-pay-app');
  const payPhonepe=document.getElementById('upi-pay-phonepe');
  const payGpay=document.getElementById('upi-pay-gpay');
  const payChoices=document.getElementById('upi-pay-choices');
  const payGuidance=document.getElementById('upi-app-guidance');
  const qrDetails=document.getElementById('upi-qr-details');
  const saveQr=document.getElementById('upi-save-qr');
  const orderLabel=document.getElementById('upi-order-ref');
  const claimButton=document.getElementById('upi-paid-claim');
  const feedback=document.getElementById('upi-payment-feedback');
  const userAgent=navigator.userAgent || '';
  const isAndroid=/Android/i.test(userAgent);
  const isIOS=/iPhone|iPad|iPod/i.test(userAgent) || (navigator.platform==='MacIntel' && navigator.maxTouchPoints>1);
  const isMobile=isIOS||isAndroid;
  // iOS has no generic UPI app chooser. Generic upi://pay can open WhatsApp
  // or fail. Offer explicit app links instead, directly from a user click.
  function appPaymentLink(intent, scheme){
    if(typeof intent!=='string' || !/^upi:\/\/pay\?/i.test(intent)) return null;
    return scheme + intent.slice('upi://pay'.length);
  }
  // A customer click is only a payment *report*, not bank-verified receipt.
  // Keep the order in pending_verification until staff checks PhonePe Business.
  // A customer may come back from an external UPI app. Keep a manual resume
  // option, but never trap them in checkout after refreshing the website.
  const pendingKey='purefruit_upi_pending';
  function forgetLocalPayment(){
    try{sessionStorage.removeItem(pendingKey);}catch(e){}
  }
  function restartWebsite(){
    forgetLocalPayment();
    // A full document navigation, not a #top hash jump: new form and fresh pricing.
    window.location.assign('/');
  }
  function addRestartButton(host){
    if(!host || host.querySelector('.purefruit-restart'))return;
    const button=document.createElement('button');
    button.type='button';
    button.className='button button-outline purefruit-restart';
    button.textContent='Back to Home / Start a new order';
    button.style.cssText='display:block;width:100%;margin-top:16px;text-align:center';
    button.addEventListener('click',restartWebsite);
    host.appendChild(button);
  }
  function offerResumeLink(ref){
    if(!/^PF-[A-Za-z0-9-]{8,40}$/.test(ref)){
      forgetLocalPayment();return;
    }
    const panel=document.createElement('div');
    panel.className='form-success';
    panel.style.cssText='margin:12px 0 18px;padding:14px;';
    const label=document.createElement('p');
    label.textContent=`Previous order ${ref} may still be awaiting payment.`;
    const resume=document.createElement('button');
    resume.type='button';
    resume.className='button button-outline';
    resume.textContent='Resume previous payment';
    resume.style.cssText='margin:8px 8px 8px 0;';
    const dismiss=document.createElement('button');
    dismiss.type='button';
    dismiss.textContent='Dismiss';
    dismiss.className='button button-outline';
    dismiss.style.cssText='margin:8px 0;';
    resume.addEventListener('click',async()=>{
      resume.disabled=true;
      try{
        await showPayment(ref);
        panel.remove();
        if(!qrBox.hidden)qrBox.scrollIntoView({block:'start',behavior:'smooth'});
      }catch(e){
        forgetLocalPayment();panel.remove();
        showError('Could not resume the old payment. You can place a new order or contact PureFruit.');
      }
    });
    dismiss.addEventListener('click',()=>{forgetLocalPayment();panel.remove();});
    panel.append(label,resume,dismiss);
    const instruction=form.querySelector('.after-submit');
    if(instruction)instruction.insertAdjacentElement('afterend',panel);
    else form.insertBefore(panel,form.firstChild);
  }
  function showPaymentAcknowledgement(ref, verified=false){
    const heading=document.createElement('strong');
    heading.textContent=verified ? 'Payment confirmed — thank you!' : 'Thank you for your payment!';
    const message=document.createElement('p');
    message.textContent=verified
      ? 'Your payment has been verified and your subscription is confirmed. Your team-confirmed delivery schedule is ready.'
      : 'We have received your payment notification. Our team will verify the payment and confirm your delivery details. Once confirmed, your selected delivery schedule will begin. If your preferred start date has passed, we will confirm the next available weekday.';
    const orderId=document.createElement('p');
    orderId.textContent=`PureFruit order reference: ${ref}`;
    success.replaceChildren(heading,message,orderId);
    forgetLocalPayment();
    addRestartButton(success);
    if(!success.querySelector('.purefruit-my-orders')){
      const history=document.createElement('a');
      history.href='/my-orders';history.className='button button-outline purefruit-my-orders';
      history.textContent='View My Orders';
      history.style.cssText='display:block;text-align:center;margin-top:9px';
      success.appendChild(history);
    }
    success.hidden=false;
    qrBox.hidden=true; // No duplicate-payment prompt after reporting.
    success.scrollIntoView({block:'center',behavior:'smooth'});
  }
  function freezeForm(){
    form.querySelectorAll('fieldset input, fieldset select, .invisible-field').forEach(el=>{el.disabled=true;});
    submit.disabled=true;submit.textContent='UPI payment details below';
  }
  async function showPayment(ref){
    const response=await fetch(`/api/upi/orders/${encodeURIComponent(ref)}/payment`,{credentials:'same-origin',cache:'no-store'});
    const data=await response.json().catch(()=>({}));
    if(!response.ok)throw new Error(data.error||'Unable to load UPI payment details.');
    currentRef=ref;
    orderLabel.textContent=`Order reference: ${ref}`;
    if(data.status==='paid'){
      freezeForm();showPaymentAcknowledgement(ref,true);return;
    }
    if(data.status==='pending_verification'){
      freezeForm();showPaymentAcknowledgement(ref);return;
    }
    paymentIntent=data.intent;
    qrPrice.textContent=`₹${Number(data.amount).toLocaleString('en-IN')}`;
    // Per-order dynamic QR is rendered by our server, never by a third party.
    qrImage.src=data.qr;qrImage.hidden=false;
    saveQr.href=data.qr;saveQr.hidden=false;
    const phonepeLink=appPaymentLink(paymentIntent,'phonepe://pay');
    const gpayLink=appPaymentLink(paymentIntent,'tez://upi/pay');
    if(isMobile && phonepeLink && gpayLink){
      payPhonepe.href=phonepeLink;payPhonepe.hidden=false;
      payGpay.href=gpayLink;payGpay.hidden=false;
      // Generic UPI can open WhatsApp on iOS; only offer it on Android.
      payApp.href=paymentIntent;payApp.hidden=!isAndroid;
      payChoices.hidden=false;payGuidance.hidden=false;
      qrDetails.open=false; // Quicker payment first; QR remains available.
    }else{
      payChoices.hidden=true;payGuidance.hidden=true;
      payPhonepe.hidden=true;payGpay.hidden=true;payApp.hidden=true;
      qrDetails.open=true;
    }
    qrBox.hidden=false;
    addRestartButton(qrBox);
    freezeForm();
    feedback.textContent='After paying, return here and tap “I’ve completed payment”. No UTR entry required. If an app does not open, try the other option or save the QR.';
  }
  form.addEventListener('submit',async event=>{
    event.preventDefault();error.hidden=true;success.hidden=true;
    if(currentRef){qrBox.hidden=false;qrBox.scrollIntoView({block:'start',behavior:'smooth'});return;}
    // Refresh again at submission time so an open page can't silently keep yesterday's price.
    await refreshCheckoutConfig();
    phoneField.value=normalizeIndianPhone(phoneField.value);
    if(!form.reportValidity())return;
    const date=startField.value;
    if(!date||date<minStart||!checkoutConfig.start_dates.some(x=>x.value===date)){
      showError('Please select a Monday–Friday date from the list.');return;
    }
    const data={name:form.elements.name.value.trim(),phone:form.elements.phone.value.trim(),tower:form.elements.tower.value.trim(),flat:form.elements.flat.value.trim(),plan_days:Number(form.elements.plan_days.value),delivery_slot:form.elements.delivery_slot.value,start_date:date,website:form.elements.website.value};
    if(!/^[6-9]\d{9}$/.test(data.phone)){showError('Enter a valid 10-digit Indian mobile number.');return;}
    submit.disabled=true;submit.textContent='Saving your order…';
    try{
      const result=await jsonPost('/api/upi/orders',data);
      currentRef=result.reference;
      try{sessionStorage.setItem(pendingKey,currentRef);}catch(e){}
      await showPayment(currentRef);
      showSuccess(`Order ${currentRef} saved. Pay ₹${result.amount} using the QR or UPI button below.`);
      qrBox.scrollIntoView({block:'start',behavior:'smooth'});
    }catch(err){showError(err.message);if(!currentRef){submit.disabled=false;submit.textContent='Place Order';}}
  });
  // Do NOT reopen checkout on every refresh. On browsers that reload when
  // returning from a payment app, offer an explicit recovery button instead.
  try{
    const previousOrder=sessionStorage.getItem(pendingKey);
    if(previousOrder)offerResumeLink(previousOrder);
  }catch(e){}
  claimButton.addEventListener('click',async ()=>{
    if(!currentRef)return;
    claimButton.disabled=true;claimButton.textContent='Reporting payment…';
    try{
      await jsonPost(`/api/upi/orders/${encodeURIComponent(currentRef)}/claim`,{});
      claimButton.textContent='Payment reported';
      showPaymentAcknowledgement(currentRef);
      // Preserve the order reference during this browsing session so the thank-you
      // message can be recovered after a refresh or return from a UPI app.
    }catch(err){feedback.textContent=err.message;claimButton.disabled=false;claimButton.textContent="I've completed payment";}
  });
  // A deliberate Pay Now click in My Orders resumes the *same* order and amount.
  // Remove the query parameter after opening so a later page refresh is clean.
  const restoreRef = new URLSearchParams(window.location.search).get('resume');
  if(restoreRef && /^PF-[A-Za-z0-9-]{8,40}$/.test(restoreRef)){
    window.history.replaceState(null,'',window.location.pathname+'#order');
    showPayment(restoreRef).then(()=>{
      qrBox.scrollIntoView({block:'start',behavior:'smooth'});
    }).catch(err=>showError(err.message||'This order cannot be resumed. Contact PureFruit.'));
  }
  // Never assume returning from the payment app means success.
})();
