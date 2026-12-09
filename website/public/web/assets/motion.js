document.addEventListener('visibilitychange',()=>document.documentElement.style.setProperty('--cloud-motion',document.hidden?'paused':'running'));
