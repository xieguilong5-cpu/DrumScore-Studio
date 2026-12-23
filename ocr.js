ObjC.import('Foundation'); ObjC.import('Vision');
function run(args) {
 const fm=$.NSFileManager.defaultManager;
 const dir=args[0];
 const files=ObjC.deepUnwrap(fm.contentsOfDirectoryAtPathError(dir,null)).filter(x=>x.endsWith('.png')).sort();
 const out={};
 for(const f of files){
  const request=$.VNRecognizeTextRequest.alloc.init;
  request.recognitionLevel=0;
  request.usesLanguageCorrection=false;
  request.recognitionLanguages=$(['en-US']);
  const handler=$.VNImageRequestHandler.alloc.initWithURLOptions($.NSURL.fileURLWithPath(dir+'/'+f),$({}));
  handler.performRequestsError($([request]),null);
  const results=request.results;
  const words=[];
  for(let i=0;i<results.count;i++){words.push(ObjC.unwrap(results.objectAtIndex(i).topCandidates(1).firstObject.string));}
  out[f.slice(0,-4)]=words.join(' ');
 }
 const str=$(JSON.stringify(out,null,2));
 str.writeToFileAtomicallyEncodingError(args[1],true,$.NSUTF8StringEncoding,null);
 return files.length;
}
