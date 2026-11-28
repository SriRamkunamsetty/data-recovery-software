# Microsoft Store Deployment Guide for RecoverX

This guide provides the end-to-end instructions for packaging and deploying **RecoverX** to the **Microsoft Store** as a Windows desktop `.msix` package.

---

## 1. Overview of Architecture

RecoverX is packaged as a **Win32 Full-Trust Desktop Application** in the **MSIX Container format**:
* **Package Format:** MSIX (`.msix` / AppX)
* **Application Architecture:** Windows x64 (compatible with Windows 10 build 17763+ and Windows 11)
* **Capability:** `<rescap:Capability Name="runFullTrust"/>` (standard for Win32 apps distributed on Microsoft Store)
* **Identity:** Defined in [`packaging/AppxManifest.xml`](../packaging/AppxManifest.xml) (`Version="1.0.0.0"`)

---

## 2. Pre-Requisites

1. **Microsoft Partner Center Account:**
   * Register a Microsoft Developer account at [partner.microsoft.com](https://partner.microsoft.com/dashboard).
   * Complete account verification ($19 individual / $99 company fee).
2. **Windows 10/11 SDK:**
   * `MakeAppx.exe` (e.g. `C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64\makeappx.exe`)
   * `SignTool.exe` (e.g. `C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64\signtool.exe`)

---

## 3. How to Generate Assets and Package the MSIX File

MSIX packaging uses two scripts in [`packaging/`](../packaging/):

1. **Build the PyInstaller `onedir` bundle** (prerequisite):
   ```powershell
   python packaging\build_exe.py
   ```
2. **Generate Microsoft Store asset logos** (run whenever `assets/icon.png` changes; writes PNGs into `packaging/msix_assets/`):
   ```powershell
   $env:QT_QPA_PLATFORM = "offscreen"
   python packaging\generate_store_assets.py
   ```
   Generates `Square44x44Logo.png`, `Square44x44Logo.targetsize-24_altform-unplated.png`, `Square44x44Logo.targetsize-48_altform-unplated.png`, `Square150x150Logo.png`, `StoreLogo.png`, `SplashScreen.png`, and `Wide310x150Logo.png` inside `packaging/msix_assets/`.
3. **Pack the `.msix` bundle** with [`packaging/build_msix.py`](../packaging/build_msix.py):
   ```powershell
   python packaging\build_msix.py
   ```
   `build_msix.py` copies `dist/recoverx/`, `packaging/AppxManifest.xml`, and the existing `packaging/msix_assets/` directory into `dist/msix_layout/` and invokes `makeappx.exe` to produce `dist/RecoverX-v1.0.0-Store.msix`. (Note: `build_msix.py` does not invoke `generate_store_assets.py` automatically.)

---

## 4. Microsoft Store Submission Walkthrough

### Step 1: Reserve the Application Name
1. Sign in to the [Microsoft Partner Center](https://partner.microsoft.com/dashboard).
2. Click **Apps and games** > **New product** > **MSIX or PWA app**.
3. Enter your app name: `RecoverX` (or `RecoverX Forensic Data Recovery`).
4. Click **Reserve product name**.

### Step 2: Update Package Identity with Your Partner Center Credentials
1. In Partner Center, go to **Product management** > **Package identity**.
2. Copy your unique values:
   * **Package/Identity/Name:** e.g., `YourCompany.RecoverX`
   * **Package/Identity/Publisher:** e.g., `CN=12345678-ABCD-EF01-2345-6789ABCDEF01`
   * **Package/Properties/PublisherDisplayName:** e.g., `Your Name`
3. Update these fields in [`packaging/AppxManifest.xml`](../packaging/AppxManifest.xml):
   ```xml
   <Identity
     Name="YOUR_PARTNER_CENTER_NAME"
     ProcessorArchitecture="x64"
     Publisher="YOUR_PARTNER_CENTER_PUBLISHER_CN"
     Version="1.0.0.0" />
   ```
4. Re-run `python packaging\build_msix.py` to regenerate `dist/RecoverX-v1.0.0-Store.msix`.

### Step 3: Run Windows App Certification Kit (WACK)
Before uploading, test your `.msix` with the official certification kit:
```powershell
appcert.exe test -apptype desktop -packagepath "dist\RecoverX-v1.0.0-Store.msix" -reportoutputpath "dist\wack_report.xml"
```
Ensure all tests (Manifest compliance, Security features, Binary analysis) pass.

### Step 4: Complete the Store Listing
In Partner Center, complete the required submission sections:
1. **Pricing & Availability:** Select pricing and target markets.
2. **Properties:** Category **Utilities & Tools** > **File Management**; hardware requirements Minimum 4 GB RAM, 64-bit CPU.
3. **Store Listing:** Upload UI screenshots from `website/assets/` and app icon `packaging/msix_assets/StoreLogo.png`.
4. **Packages:** Upload `dist/RecoverX-v1.0.0-Store.msix`.
5. **Licensing & Legal Compliance:** Ensure final `LICENSE` selection and Authenticode signing obligations are finalized prior to public release.

### Step 5: Submit for Certification
* Click **Submit to the Store**.
* Microsoft's automated and manual review typically completes within 24 to 72 hours.

---

## 5. Local Sideloading / Testing (Without Store)

To install and test the `.msix` package locally before submitting to the Store:

1. Enable Developer Mode in Windows:
   * **Settings** > **System** > **For developers** > Turn on **Developer Mode**.
2. Create and trust a local test certificate:
   ```powershell
   # Create test cert
   $cert = New-SelfSignedCertificate -Type Custom -Subject "CN=RecoverXForensics" -KeyUsage DigitalSignature -FriendlyName "RecoverX Test Cert" -CertStoreLocation "Cert:\CurrentUser\My"

   # Export certificate
   Export-Certificate -Cert $cert -FilePath "dist\RecoverXTest.cer"

   # Install into Trusted People (Admin)
   Import-Certificate -FilePath "dist\RecoverXTest.cer" -CertStoreLocation "Cert:\LocalMachine\TrustedPeople"

   # Sign the MSIX (export PFX first with password if using /f)
   & "C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64\signtool.exe" sign /fd SHA256 /a /f "dist\RecoverXTest.pfx" "dist\RecoverX-v1.0.0-Store.msix"
   ```
3. Double-click `dist\RecoverX-v1.0.0-Store.msix` and click **Install** in the Windows App Installer window.
