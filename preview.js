ObjC.import('Foundation'); ObjC.import('AppKit');
function run(args){
 const rep=$.NSPDFImageRep.alloc.initWithData($.NSData.dataWithContentsOfFile(args[0]));
 if(!rep)throw Error('Cannot read PDF');
 $.NSFileManager.defaultManager.createDirectoryAtPathWithIntermediateDirectoriesAttributesError(args[1],true,$({}),null);
 const count=Number(rep.pageCount);const files=[];
 for(let i=0;i<count;i++){
  rep.currentPage=i;const size=rep.bounds.size;const width=Math.round(Number(size.width)*1.5),height=Math.round(Number(size.height)*1.5);
  const bitmap=$.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(null,width,height,8,4,true,false,$.NSDeviceRGBColorSpace,0,0);
  const context=$.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap);
  $.NSGraphicsContext.saveGraphicsState;$.NSGraphicsContext.setCurrentContext(context);
  $.NSColor.whiteColor.setFill;const rect=$.NSMakeRect(0,0,width,height);$.NSBezierPath.fillRect(rect);rep.drawInRect(rect);$.NSGraphicsContext.restoreGraphicsState;
  const png=bitmap.representationUsingTypeProperties(4,$({}));const file=args[1]+'/page-'+(i+1)+'.png';
  if(!png.writeToFileAtomically(file,true))throw Error('Cannot save preview');files.push('preview/page-'+(i+1)+'.png');
 }
 return JSON.stringify(files);
}
