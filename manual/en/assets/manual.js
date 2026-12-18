
(function(){
  var b=document.getElementById('bmenu');
  if(b){b.addEventListener('click',function(){document.body.classList.toggle('open');});}
  var f=document.getElementById('sfilter');
  if(f){
    var links=[].slice.call(document.querySelectorAll('.side a.it'));
    var heads=[].slice.call(document.querySelectorAll('.side .sgroup'));
    f.addEventListener('input',function(){
      var q=f.value.trim().toLowerCase();
      links.forEach(function(a){
        var hit=!q||a.textContent.toLowerCase().indexOf(q)>=0;
        a.style.display=hit?'':'none';
      });
      heads.forEach(function(h){
        var n=h.nextElementSibling,any=false;
        while(n&&n.classList&&n.classList.contains('it')){
          if(n.style.display!=='none'){any=true;break;}
          n=n.nextElementSibling;
        }
        h.style.display=any?'':'none';
      });
    });
  }
})();
