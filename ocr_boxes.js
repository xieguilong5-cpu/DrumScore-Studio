ObjC.import('Foundation'); ObjC.import('AppKit'); ObjC.import('Vision');
// Local Vision OCR with positions: [{text, x, y, w, h}] in top-left pixel coordinates.
function run(args) {
 const fm=$.NSFileManager.defaultManager;const dir=args[0];
 const files=ObjC.deepUnwrap(fm.contentsOfDirectoryAtPathError(dir,null)).filter(x=>x.endsWith('.png')).sort();
 const out={};
 for(const f of files){
  const url=$.NSURL.fileURLWithPath(dir+'/'+f);
  const img=$.NSImage.alloc.initWithContentsOfURL(url);const rep=img.representations.objectAtIndex(0);
  const W=rep.pixelsWide,H=rep.pixelsHigh;
  const request=$.VNRecognizeTextRequest.alloc.init;
  request.recognitionLevel=0;request.usesLanguageCorrection=false;
  request.recognitionLanguages=$(['zh-Hans','en-US']);
  const handler=$.VNImageRequestHandler.alloc.initWithURLOptions(url,$({}));
  handler.performRequestsError($([request]),null);
  const results=request.results;const items=[];
  for(let i=0;i<results.count;i++){
   const o=results.objectAtIndex(i);const b=o.boundingBox;
   items.push({text:ObjC.unwrap(o.topCandidates(1).firstObject.string),x:b.origin.x*W,y:(1-b.origin.y-b.size.height)*H,w:b.size.width*W,h:b.size.height*H});
  }
  out[f.slice(0,-4)]=items;
 }
 $(JSON.stringify(out)).writeToFileAtomicallyEncodingError(args[1],true,$.NSUTF8StringEncoding,null);
 return files.length;
}
