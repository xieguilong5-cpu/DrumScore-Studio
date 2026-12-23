// Draws a QR code with Core Image: osascript -l JavaScript qr.js <text> <out.png>
ObjC.import('CoreImage');ObjC.import('AppKit');
function run(argv){
    const f=$.CIFilter.filterWithName('CIQRCodeGenerator');
    f.setValueForKey($(argv[0]).dataUsingEncoding($.NSUTF8StringEncoding),'inputMessage');
    f.setValueForKey($('M'),'inputCorrectionLevel');
    const rep=$.NSCIImageRep.imageRepWithCIImage(f.outputImage);
    const image=$.NSImage.alloc.initWithSize(rep.size);image.addRepresentation(rep);
    const bitmap=$.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
    bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG,$()).writeToFileAtomically(argv[1],true);
}
