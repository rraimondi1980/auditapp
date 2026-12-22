/* Drawings used across the site: one per kind of finding, and rows of chairs for seats.
   They sit on a flat base so they can stand on a line. */
(function(){
  var R="#D22F1B",RD="#B32412",K="#1C1712",KD="#332B24",F='font-family="Archivo,Arial,sans-serif"';
  function chair(c,d){return '<rect x="46" y="150" width="8" height="34" fill="'+c+'"/><path d="M20 190c6-10 18-12 30-12s24 2 30 12h-8c-5-4-13-5-22-5s-17 1-22 5z" fill="'+c+'"/><circle cx="22" cy="193" r="5" fill="'+c+'"/><circle cx="50" cy="194" r="5" fill="'+c+'"/><circle cx="78" cy="193" r="5" fill="'+c+'"/><rect x="12" y="76" width="76" height="78" rx="15" fill="'+c+'"/><rect x="20" y="84" width="60" height="62" rx="9" fill="'+d+'"/>'}
  function bill(x,y,c,l){return '<path d="M'+x+' '+y+'h72v98l-9 -7-9 7-9-7-9 7-9-7-9 7-9-7-9 7z" fill="'+c+'" stroke="'+K+'" stroke-width="4" stroke-linejoin="round"/><path d="M'+(x+14)+' '+(y+20)+'h28M'+(x+14)+' '+(y+38)+'h44M'+(x+14)+' '+(y+54)+'h44" stroke="'+l+'" stroke-width="6"/>'}
  function svg(vb,body){return '<svg viewBox="'+vb+'" aria-hidden="true" focusable="false">'+body+"</svg>"}
  var tag='<path d="M4 58 36 14c3-4 6-6 11-6h61c8 0 13 5 13 13v77c0 8-5 13-13 13H47c-5 0-8-2-11-6z" fill="#fff" stroke="'+K+'" stroke-width="4"/><circle cx="29" cy="59" r="7" fill="'+K+'"/>';
  var A={
    chair:svg("8 74 84 125",chair(R,RD)),
    tag:svg("0 4 125 111",tag+'<path d="M81 94V34M58 57l23-24 23 24" fill="none" stroke="'+R+'" stroke-width="11"/>'),
    bills:svg("2 2 112 124",bill(6,6,"#fff",K)+bill(36,24,R,"#fff")),
    more:svg("8 74 172 125",chair(K,KD)+'<g transform="translate(88 0)">'+chair(R,RD)+"</g>"),
    parcel:svg("10 28 180 134",'<path d="M22 58h156v102H22z" fill="#C98A4B"/><path d="M12 30h176v32H12z" fill="#DDA061"/><path d="M86 30h28v130H86z" fill="#F3DDBB"/><path d="M146 92v36M128 110h36" stroke="'+R+'" stroke-width="10"/>'),
    calendar:svg("16 10 168 152",'<path d="M20 28h160v132H20z" fill="#fff" stroke="'+K+'" stroke-width="6"/><path d="M20 28h160v34H20z" fill="#1F6F78"/><path d="M58 14v28M142 14v28" stroke="'+K+'" stroke-width="9" stroke-linecap="round"/><g fill="'+K+'"><circle cx="46" cy="84" r="6"/><circle cx="73" cy="84" r="6"/><circle cx="100" cy="84" r="6"/><circle cx="127" cy="84" r="6"/><circle cx="154" cy="84" r="6"/><circle cx="46" cy="110" r="6"/><circle cx="73" cy="110" r="6"/><circle cx="100" cy="110" r="6"/><circle cx="127" cy="110" r="6"/><circle cx="154" cy="110" r="6"/><circle cx="46" cy="136" r="6"/><circle cx="73" cy="136" r="6"/></g><circle cx="127" cy="110" r="16" fill="none" stroke="'+R+'" stroke-width="7"/>')
  };
  var BY={ghost_charge:"chair",price_increase:"tag",above_agreed_price:"tag",over_agreed_total:"tag",duplicate_charge:"bills",seat_jump:"more",more_than_ordered:"more",new_item:"parcel",not_on_agreement:"parcel",renewal_upcoming:"calendar"};
  window.ART={
    of:function(flag){return A[BY[flag]||"bills"]},
    papers:svg("2 2 112 124",bill(6,6,"#fff",K)+bill(36,24,"#FFC629",K)),
    /** A row of small chairs: used ones dark, unused ones red. */
    seats:function(billed,used){
      var s="";for(var i=0;i<billed;i++)s+=svg("8 74 84 125",i<used?chair(K,KD):chair(R,RD));
      return '<div class="seats" role="img" aria-label="'+billed+" billed, "+used+' used">'+s+"</div>";
    }
  };
})();
