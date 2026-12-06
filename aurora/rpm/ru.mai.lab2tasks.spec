Name:       ru.mai.lab2tasks
Summary:    Offline tasks and WebSocket notifications for Aurora OS
Version:    1.1.0
Release:    2
Group:      Applications
License:    MIT
Source0:    %{name}-%{version}.tar.gz

BuildRequires: cmake
BuildRequires: ninja
BuildRequires: pkgconfig(auroraapp)
BuildRequires: pkgconfig(Qt5Core)
BuildRequires: pkgconfig(Qt5Network)
BuildRequires: pkgconfig(Qt5WebSockets)
BuildRequires: pkgconfig(Qt5Qml)
BuildRequires: pkgconfig(Qt5Quick)
BuildRequires: pkgconfig(Qt5Sql)

# QSQLITE is supplied by the Aurora OS image.
Requires: sailfishsilica-qt5

%description
Native HTTPS REST task client with a SQLite offline queue and WebSocket notifications.

%prep
%autosetup

%build
%cmake -GNinja
%ninja_build

%install
%ninja_install

%files
%defattr(-,root,root,-)
%{_bindir}/%{name}
%defattr(644,root,root,-)
%{_datadir}/%{name}
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/*/apps/%{name}.png
