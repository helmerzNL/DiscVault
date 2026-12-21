function normalizeImportBarcode(value) {
  return String(value || "").replace(/\D/g, "");
}

function validateImportBarcode(code) {
  const value = normalizeImportBarcode(code);
  if (value.length !== 12 && value.length !== 13) return false;
  // Both UPC-A and EAN-13 weight the digit before the check digit by three.
  let sum = 0;
  for (let distance = 1; distance < value.length; distance++) {
    const digit = Number(value[value.length - 1 - distance]);
    sum += digit * (distance % 2 ? 3 : 1);
  }
  return (10 - (sum % 10)) % 10 === Number(value[value.length - 1]);
}

function parseImportBatchBarcodes(value) {
  const valid = [];
  const invalid = [];
  const candidates = new Set(String(value || "").match(/[0-9]+/g) || []);
  for (const barcode of candidates) {
    if (validateImportBarcode(barcode)) valid.push(barcode);
    else invalid.push(barcode);
  }
  return {valid, invalid};
}
