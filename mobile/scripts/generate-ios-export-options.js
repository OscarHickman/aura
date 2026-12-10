#!/usr/bin/env node
/**
 * Generate an Apple xcodebuild ExportOptions.plist for TestFlight / App Store Connect distribution.
 */

const fs = require('fs');

function escapeXml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

function buildExportOptionsPlist({
  bundleId = 'com.oscarhickman.aura',
  teamId,
  profileName,
  method = 'app-store-connect',
}) {
  if (!teamId) {
    throw new Error('IOS_TEAM_ID is required to generate ExportOptions.plist');
  }
  if (!profileName) {
    throw new Error('Provisioning profile name is required to generate ExportOptions.plist');
  }

  return `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>destination</key>
  <string>export</string>
  <key>method</key>
  <string>${escapeXml(method)}</string>
  <key>signingStyle</key>
  <string>manual</string>
  <key>teamID</key>
  <string>${escapeXml(teamId)}</string>
  <key>stripSwiftSymbols</key>
  <true/>
  <key>uploadSymbols</key>
  <true/>
  <key>provisioningProfiles</key>
  <dict>
    <key>${escapeXml(bundleId)}</key>
    <string>${escapeXml(profileName)}</string>
  </dict>
</dict>
</plist>
`;
}

if (require.main === module) {
  const outPath = process.argv[2] || 'ExportOptions.plist';
  const xml = buildExportOptionsPlist({
    bundleId: process.env.IOS_BUNDLE_ID || 'com.oscarhickman.aura',
    teamId: process.env.IOS_TEAM_ID,
    profileName: process.env.IOS_PROVISIONING_PROFILE_NAME,
    method: process.env.IOS_EXPORT_METHOD || 'app-store-connect',
  });
  fs.writeFileSync(outPath, xml, 'utf8');
  console.log(`Wrote iOS ExportOptions.plist to ${outPath}`);
}

module.exports = { buildExportOptionsPlist };
